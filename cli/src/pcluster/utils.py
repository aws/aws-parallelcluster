# Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You may not use this file except in compliance with
# the License. A copy of the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "LICENSE.txt" file accompanying this file. This file is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES
# OR CONDITIONS OF ANY KIND, express or implied. See the License for the specific language governing permissions and
# limitations under the License.
import asyncio
import datetime
import functools
import itertools
import json
import logging
import os
import random
import re
import string
import sys
import time
import urllib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha1, sha256
from importlib.metadata import version
from importlib.resources import files  # nosemgrep: python.lang.compatibility.python37.python37-compatibility-importlib2
from io import BytesIO
from shlex import quote
from typing import Callable, NoReturn
from urllib.error import URLError
from urllib.parse import urlparse

import boto3
import dateutil.parser
import yaml
from packaging.version import parse
from yaml import SafeLoader
from yaml.constructor import ConstructorError
from yaml.resolver import BaseResolver

from pcluster.aws.common import get_region
from pcluster.constants import (
    SUPPORTED_OSES_FOR_ARCHITECTURE,
    UNSUPPORTED_FEATURES_MAP,
    Feature,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_PARTITION = "aws"
PARTITION_MAP = {
    "cn-": "aws-cn",
    "us-gov-": "aws-us-gov",
    "us-iso-": "aws-iso",
    "us-isob-": "aws-iso-b",
}

DEFAULT_DOMAIN = "amazonaws.com"
DOMAIN_MAP = {
    "aws-cn": "amazonaws.com.cn",
    "aws-iso": "c2s.ic.gov",
    "aws-iso-b": "sc2s.sgov.gov",
}

DEFAULT_DOCS_URL = "docs.aws.amazon.com"
DOCS_URL_MAP = {
    "aws-cn": "docs.amazonaws.cn",
    "aws-iso": "docs.c2shome.ic.gov",
    "aws-iso-b": "docs.sc2shome.sgov.gov",
}


def get_partition(region: str = None):
    """Get partition for the given region. If region is None, consider the region set in the environment."""
    _region = get_region() if region is None else region
    return next(
        (partition for region_prefix, partition in PARTITION_MAP.items() if _region.startswith(region_prefix)),
        DEFAULT_PARTITION,
    )


def get_url_domain_suffix(partition: str = None):
    """Get domain for the given partition. If partition is None, consider the partition set in the environment."""
    _partition = get_partition() if partition is None else partition
    return DOMAIN_MAP.get(_partition, DEFAULT_DOMAIN)


def get_docs_base_url(partition: str = None):
    """Get the docs url for the given partition. If partition is None, consider the partition set in the environment."""
    _partition = get_partition() if partition is None else partition
    return DOCS_URL_MAP.get(_partition, DEFAULT_DOCS_URL)


def get_service_endpoint(service: str, region: str):
    partition = get_partition(region)
    domain = get_url_domain_suffix(partition)
    return f"https://{service}.{region}.{domain}"


def replace_url_parameters(url):
    """Replace ${Region} and ${URLSuffix} in url."""
    return url.replace("${Region}", get_region()).replace("${URLSuffix}", get_url_domain_suffix())


def generate_random_name_with_prefix(name_prefix):
    """
    Generate a random name that is no more than 63 characters long, with the given prefix.

    Example: <name_prefix>-4htvo26lchkqeho1
    """
    random_string = generate_random_prefix()
    output_name = "-".join([name_prefix.lower()[: 63 - len(random_string) - 1], random_string])
    return output_name


def generate_random_prefix():
    """
    Generate a random prefix that is 16 characters long.

    Example: 4htvo26lchkqeho1
    """
    # A nosec comment is appended to the following line in order to disable the B311 check.
    # The random.choice is used to generate random string for names.
    # [B311:blacklist] Standard pseudo-random generators are not suitable for security/cryptographic purposes.
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(16))  # nosec B311


def _add_file_to_zip(zip_file, path, arcname):
    """
    Add the file at path under the name arcname to the archive represented by zip_file.

    :param zip_file: zipfile.ZipFile object
    :param path: string; path to file being added
    :param arcname: string; filename to put bytes from path under in created archive
    """
    with open(path, "rb") as input_file:
        zinfo = zipfile.ZipInfo(filename=arcname)
        zinfo.external_attr = 0o644 << 16
        zip_file.writestr(zinfo, input_file.read())


def zip_dir(path):
    """
    Create a zip archive containing all files and dirs rooted in path.

    The archive is created in memory and a file handler is returned by the function.
    :param path: directory containing the resources to archive.
    :return: file handler pointing to the compressed archive.
    """
    file_out = BytesIO()
    with zipfile.ZipFile(file_out, "w", zipfile.ZIP_DEFLATED) as ziph:
        for root, _, files_list in os.walk(path):
            for file in files_list:
                _add_file_to_zip(
                    ziph,
                    os.path.join(root, file),
                    os.path.relpath(os.path.join(root, file), start=path),
                )
    file_out.seek(0)
    return file_out


def get_supported_os_for_architecture(architecture):
    """Return list of supported OSes for the specified architecture."""
    return SUPPORTED_OSES_FOR_ARCHITECTURE.get(architecture, [])


def is_feature_supported(feature: Feature, region: str = None):
    """
    Check if a feature is supported for the given region.

    If region is None, consider the region set in the environment.
    """
    _region = get_region() if region is None else region
    prefixes_of_unsupported_regions = UNSUPPORTED_FEATURES_MAP.get(feature, [])
    return all(not _region.startswith(region_prefix) for region_prefix in prefixes_of_unsupported_regions)


def to_utc_datetime(time_in, default_timezone=datetime.timezone.utc) -> datetime.datetime:
    """
    Convert a given string, datetime or int into utc datetime.

    :param time_in: Time in a format that may be parsed, integers are assumed to
    be timestamps in UTC timezone.
    :param default_timezone: Timezone to assum in the event that the time is
    unspecified in the input parameter. This applies only for datetime and str inputs
    :return: time as a datetime in UTC timezone
    """
    if isinstance(time_in, int):
        if time_in > 1e12:
            time_in /= 1000
        time_ = datetime.datetime.fromtimestamp(time_in, tz=datetime.timezone.utc)
        time_ = time_.replace(tzinfo=datetime.timezone.utc)
    elif isinstance(time_in, str):
        time_ = dateutil.parser.parse(time_in)
    elif isinstance(time_in, datetime.date):
        time_ = time_in
    else:
        raise TypeError("to_utc_datetime object must be 'str', 'int' or 'datetime'.")
    if time_.tzinfo is None:
        time_ = time_.replace(tzinfo=default_timezone)
    return time_.astimezone(datetime.timezone.utc)


def to_iso_timestr(time_in: datetime.datetime) -> str:
    """
    Convert a given datetime ISO 8601 format with milliseconds.

    :param time_in: datetime to be converted
    :return: time in ISO 8601 UTC format with ms (e.g. 2021-07-15T01:22:02.655Z)
    """
    if time_in.tzinfo is None:
        time_ = time_in.replace(tzinfo=datetime.timezone.utc)
    else:
        time_ = time_in.astimezone(datetime.timezone.utc)
    return to_utc_datetime(time_).isoformat(timespec="milliseconds")[:-6] + "Z"


def datetime_to_epoch(datetime_in: datetime.datetime) -> int:
    """Convert UTC datetime to unix epoch datetime with milliseconds."""
    return int(datetime_in.timestamp() * 1000)


def to_camel_case(snake_case_word):
    """Convert the given snake case word into a camelCase one."""
    pascal = to_pascal_case(snake_case_word)
    return pascal[0].lower() + pascal[1:]


def to_pascal_case(snake_case_word):
    """Convert the given snake case word into a PascalCase one."""
    parts = iter(snake_case_word.split("_"))
    return "".join(word.title() for word in parts)


def to_kebab_case(input):
    """Convert a string into its kebab case representation."""
    str1 = re.sub("(.)([A-Z][a-z]+)", r"\1-\2", input).replace("_", "-")
    return re.sub("([a-z0-9])([A-Z])", r"\1-\2", str1).lower()


def to_snake_case(input):
    """Convert a string into its snake case representation."""
    str1 = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", input).replace("-", "_")
    return re.sub("([a-z0-9])([A-Z])", r"\1_\2", str1).lower()


def get_stack_output_value(stack_outputs, output_key):
    """
    Get output value from Cloudformation Stack Output.

    :param stack_outputs: Cloudformation Stack Outputs
    :param output_key: Output Key
    :return: OutputValue if that output exists, otherwise None
    """
    return next((o.get("OutputValue") for o in stack_outputs if o.get("OutputKey") == output_key), None)


def verify_stack_status(stack_name, waiting_states, successful_states):
    """
    Wait for the stack creation to be completed and notify if the stack creation fails.

    :param stack_name: the stack name that we should verify
    :param waiting_states: list of status to wait for
    :param successful_states: list of final status considered as successful
    :return: True if the final status is in the successful_states list, False otherwise.
    """
    from pcluster.aws.aws_api import AWSApi  # pylint: disable=import-outside-toplevel

    status = AWSApi.instance().cfn.describe_stack(stack_name).get("StackStatus")
    resource_status = ""
    while status in waiting_states:
        status = AWSApi.instance().cfn.describe_stack(stack_name).get("StackStatus")
        events = AWSApi.instance().cfn.get_stack_events(stack_name)["StackEvents"][0]
        resource_status = ("Status: %s - %s" % (events.get("LogicalResourceId"), events.get("ResourceStatus"))).ljust(
            80
        )
        sys.stdout.write("\r%s" % resource_status)
        sys.stdout.flush()
        time.sleep(5)
    # print the last status update in the logs
    if resource_status != "":
        LOGGER.debug(resource_status)
    return status in successful_states


def get_templates_bucket_path():
    """Return a string containing the path of bucket."""
    region = get_region()
    return (
        f"https://{region}-aws-parallelcluster.s3.{region}.{get_url_domain_suffix()}/"
        f"parallelcluster/{get_installed_version()}/templates/"
    )


def get_installed_version(base_version_only: bool = False):
    """Get the version of the installed aws-parallelcluster package."""
    pkg_version = version("aws-parallelcluster")
    return pkg_version if not base_version_only else parse(pkg_version).base_version


def warn(message):
    """Print a warning message."""
    print(f"WARNING: {message}")


def error(message) -> NoReturn:
    """Raise SystemExit exception to the stderr."""
    sys.exit(f"ERROR: {message}")


def get_cli_log_file():
    log_timestamp = to_iso_timestr(datetime.datetime.now())
    default_log_file = os.path.expanduser(os.path.join("~", ".parallelcluster", f"pcluster-cli-{log_timestamp}.log"))
    return os.environ.get("PCLUSTER_LOG_FILE", default=default_log_file)


def ellipsize(text, max_length):
    """Truncate the provided text to max length, adding ellipsis."""
    # Convert input text to string, just in case
    text = str(text)
    return (text[: max_length - 3] + "...") if len(text) > max_length else text


def policy_name_to_arn(policy_name):
    return "arn:{0}:iam::aws:policy/{1}".format(get_partition(), policy_name)


def get_resource_name_from_resource_arn(resource_arn):
    return resource_arn.rsplit("/", 1)[-1] if resource_arn else ""


def split_resource_prefix(resource_prefix):
    if resource_prefix:
        split_index = resource_prefix.rfind("/") + 1
        return (
            (
                None
                if split_index == 0
                else resource_prefix if split_index == len(resource_prefix) else resource_prefix[:split_index]
            ),
            (
                None
                if split_index == len(resource_prefix)
                else resource_prefix if split_index == 0 else resource_prefix[split_index:]
            ),
        )
    return None, None


def grouper(iterable, size):
    """Slice iterable into chunks of size."""
    itr = iter(iterable)
    while True:
        chunk = tuple(itertools.islice(itr, size))
        if not chunk:
            return
        yield chunk


def join_shell_args(args_list):
    return " ".join(quote(arg) for arg in args_list)


def get_url_scheme(url):
    """Parse url to get scheme."""
    return urlparse(url).scheme


def load_yaml_dict(file_path):
    """Read the content of a yaml file."""
    with open(file_path, encoding="utf-8") as conf_file:
        yaml_content = yaml_load(conf_file)

    # TODO use from cfn_flip import load_yaml
    return yaml_content


def load_json_dict(file_path):
    """Read the content of a json file."""
    with open(file_path, encoding="utf-8") as file:
        json_content = json.load(file)

    return json_content


def get_attr(obj, attributes, default=None):
    """Get nested object attribute and return default if attr does not exist."""
    for attribute in attributes.split("."):
        obj = getattr(obj, attribute, None)
        if obj is None:
            return default
    return obj


def yaml_load(stream):
    yaml.add_constructor(
        tag=BaseResolver.DEFAULT_MAPPING_TAG, constructor=yaml_no_duplicates_constructor, Loader=SafeLoader
    )
    # Read the integers written with a leading zero, for example 0755, as strings instead of octal numbers (YAML 1.1),
    # so that a file mode written as 0644 is not silently read as 420.
    # The constructor is registered on SafeLoader, so it applies to every yaml.safe_load call of the process.
    yaml.add_constructor(
        tag="tag:yaml.org,2002:int", constructor=_yaml_int_keeping_leading_zero_constructor, Loader=SafeLoader
    )
    return yaml.safe_load(stream)


def yaml_no_duplicates_constructor(loader, node, deep=False):
    """Check for duplicate keys."""
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        value = loader.construct_object(value_node, deep=deep)
        if key in mapping:
            raise ConstructorError(problem="Duplicate key found: %s" % key, problem_mark=key_node.start_mark)
        mapping[key] = value

    return loader.construct_mapping(node, deep)


def _yaml_int_keeping_leading_zero_constructor(loader, node):
    """Return the integers written with a leading zero as strings, and the other integers as SafeLoader does."""
    value = loader.construct_scalar(node)
    if re.match(r"^[-+]?0[0-9_]+$", value):
        return value
    return SafeLoader.construct_yaml_int(loader, node)


def get_http_tokens_setting(imds_support):
    """Get http tokens settings for supported IMDS version."""
    return "required" if imds_support == "v2.0" else "optional"


def remove_none_values(original_dictionary):
    """Return a dictionary without entries with None value."""
    return {key: value for key, value in original_dictionary.items() if value is not None}


def get_chunks(input_lst, desired_size=20):
    """Get a list of lists splitting the input list in chunks with a specific length."""
    for i in range(0, len(input_lst), desired_size):
        yield input_lst[i : i + desired_size]  # noqa: E203


def batch_by_property_callback(items, property_callback: Callable[..., int], batch_size):
    """
    Group a list of items into batches based on a property of each item and the specified `batch_size`.

    The property of each item is obtained using the property_callback function. This way the caller of
    `batch_by_property_size` defines which property to use for each item.
    Example: (With batch_size of 2 and property_callback=lambda item: len(item.property))
        [
            Item(property=["test-1", "test-2"]),
            Item(property=["test-3"]),
            Item(property=["test-4"]),
        ] --> [ [Item(property=["test-1", "test-2"])], [Item(property=["test-3"]), Item(property=["test-4"])] ]
    :param items: list of items to organize into batches
    :param property_callback: a callback function that returns the property(size) to use for batching
    :param batch_size: maximum size of each batch
    :return: batches of items as a list
    """
    # Avoid batching if total property count is already less than or equal to the batch_size
    if sum(property_callback(item) for item in items) < batch_size:
        yield items
        return

    batch_total_property_value, current_batch = 0, []
    for item_index, item in enumerate(items):
        property_value = property_callback(item)
        if property_callback(item) > batch_size:
            raise ValueError(
                f"{item.__class__} property callback value of {property_value} is larger than "
                f"the batch size ({batch_size}))"
            )

        if batch_total_property_value + property_value > batch_size:
            yield current_batch
            batch_total_property_value, current_batch = property_value, [item]
        else:
            batch_total_property_value += property_value
            current_batch.append(item)
        if item_index == len(items) - 1:
            # If on the last time, yield the batch
            yield current_batch


@contextmanager
def event_loop():
    """Provide an asyncio event loop, closing it on exit if this context created it.

    This is required to support Python 3.14, where asyncio.get_event_loop() raises a RuntimeError
    when there is no running loop instead of implicitly creating one. If a loop is already running
    it is reused and left open (the caller does not own it); otherwise a new loop is created and
    closed on exit to avoid leaking event loops.
    """
    try:
        loop = asyncio.get_running_loop()
        created = False
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        created = True
    try:
        yield loop
    finally:
        if created:
            loop.close()


class AsyncUtils:
    """Utility class for async functions."""

    @staticmethod
    def async_retry(stop_max_attempt_number=5, wait_fixed=1, retry_on_exception=None):
        """
        Decorate an async coroutine function to retry its execution when an exception is risen.

        :param stop_max_attempt_number: Max number of retries.
        :param wait_fixed: Wait time (in seconds) between retries.
        :param retry_on_exception: Exception to retry on.
        :return:
        """
        if retry_on_exception is None:
            retry_on_exception = (Exception,)

        def decorator(func):
            @functools.wraps(func)
            async def wrapper(*args, **kwargs):
                attempt = 0
                result = None
                while attempt <= stop_max_attempt_number:
                    try:
                        result = await func(*args, **kwargs)
                        break
                    except retry_on_exception as err:
                        if attempt < stop_max_attempt_number:
                            attempt += 1
                            await asyncio.sleep(wait_fixed)
                        else:
                            raise err
                return result

            return wrapper

        return decorator

    @staticmethod
    def async_timeout_cache(timeout=10):
        """
        Decorate a function to cache the result of a call for a given time period.

        :param timeout: Timeout in seconds.
        :return:
        """

        def decorator(func):
            _cache = {}

            @functools.wraps(func)
            async def wrapper(*args, **kwargs):
                cache_key = (func.__name__, args[1:], frozenset(kwargs.items()))
                current_time = time.time()

                if cache_key not in _cache or (_cache[cache_key][1] < current_time):
                    _cache[cache_key] = (asyncio.ensure_future(func(*args, **kwargs)), current_time + timeout)

                return await _cache[cache_key][0]

            return wrapper

        return decorator

    _thread_pool_executor: ThreadPoolExecutor = ThreadPoolExecutor()

    @staticmethod
    def async_from_sync(func):
        """
        Convert a synchronous function to an async one.

        :param func:
        :return:
        """

        @functools.wraps(func)
        async def wrapper(self, *args, **kwargs):
            return await asyncio.get_running_loop().run_in_executor(
                AsyncUtils._thread_pool_executor, lambda: func(self, *args, **kwargs)
            )

        return wrapper


def retrieve_supported_regions():
    """Retrieve the list of supported regions."""
    if not hasattr(retrieve_supported_regions, "cache"):
        region = boto3.Session().region_name or "us-east-1"
        try:
            url = "https://{region}-aws-parallelcluster.s3.{region}.{aws_domain}/supported-regions".format(
                region=region,
                aws_domain=get_url_domain_suffix(region),
            )
            with urllib.request.urlopen(url) as f:  # nosec B310 nosemgrep
                retrieve_supported_regions.cache = f.read().decode("utf-8").split("\n")
        except URLError:
            # When the file is not found on the URL, use local file. This is useful when developing new versions.
            with open(str(files(__package__) / "resources" / "supported-regions"), encoding="utf-8") as f:
                retrieve_supported_regions.cache = f.read().split("\n")
    return retrieve_supported_regions.cache


def get_service_principal(service_name: str, partition: str, region: str = None, regional: bool = False) -> str:
    """Generate the service principal for a given service."""
    domain_suffix = get_url_domain_suffix(partition)
    if regional:
        if not region:
            raise ValueError("Region must be provided when 'regional' is True.")
        return f"{service_name}.{region}.{domain_suffix}"
    else:
        return f"{service_name}.{domain_suffix}"


def format_arn(partition: str, service: str, region: str, account: str, resource: str) -> str:
    """Format an ARN string."""
    return f"arn:{partition}:{service}:{region}:{account}:{resource}"


def generate_string_hash(input_string: str, hash_length: int = 12) -> str:
    """Return first input length hex chars of sha256(str)."""
    return sha256(input_string.encode()).hexdigest()[:hash_length]


def get_needed_ultraserver_capacity_block_statuses(statuses, capacity_reservation_ids):
    needed_capacity_block_statuses = []
    for status in statuses:
        if (
            status.get("CapacityReservationStatuses")
            and status.get("CapacityReservationStatuses")[0].get("CapacityReservationId") in capacity_reservation_ids
        ):
            needed_capacity_block_statuses.append(status)
    return needed_capacity_block_statuses


def parse_json_string(value: str, raise_on_error: bool = False, default: any = None) -> any:
    """
    Parse a JSON string into a Python object.

    :param value: JSON string to parse
    :param raise_on_error: If True, raises exception on parse failure; if False, returns default
    :param default: Value to return on parse failure when raise_on_error is False
    :return: Parsed JSON object or default value on failure
    """
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError) as e:
        LOGGER.error("Failed to parse JSON string: %s. Error: %s", value, e)
        if raise_on_error:
            raise e
        return default


def _collect_leaves(d: dict, prefix: str) -> set[str]:
    """Collect all leaf paths from a dict."""
    leaves = set()
    for k, v in d.items():
        key_path = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict) and v:
            leaves.update(_collect_leaves(v, key_path))
        else:
            leaves.add(key_path)
    return leaves if leaves else {prefix} if prefix else set()


def _collect_diff_for_key(d: dict, key: str, path: str) -> set[str]:
    """Collect leaf paths for a key that exists only in one dictionary."""
    key_path = f"{path}.{key}" if path else str(key)
    if isinstance(d[key], dict) and d[key]:
        return _collect_leaves(d[key], key_path)
    return {key_path}


def get_dictionary_diff(d1: dict, d2: dict, path: str = "") -> set[str]:
    """
    Recursively find all leaf paths where two dictionaries differ.

    Returns a set of dot-notation paths (e.g., "cluster.settings.enabled") where
    the dictionaries have different values, including added or removed keys.
    Always returns leaf paths, never intermediate dict paths.

    :param d1: First dictionary to compare (if None, treated as empty dict)
    :param d2: Second dictionary to compare (if None, treated as empty dict)
    :param path: Current path prefix (used for recursion)
    :return: Set of dot-notation paths where dictionaries differ.
             If no differences detected return empoty set.
    """
    d1 = d1 or {}
    d2 = d2 or {}

    diffs: set[str] = set()
    keys1, keys2 = set(d1.keys()), set(d2.keys())

    # Collect paths that are added or remove
    for k in keys1 - keys2:
        diffs.update(_collect_diff_for_key(d1, k, path))

    for k in keys2 - keys1:
        diffs.update(_collect_diff_for_key(d2, k, path))

    # Compare paths
    for k in keys1 & keys2:
        key_path = f"{path}.{k}" if path else str(k)
        if isinstance(d1[k], dict) and isinstance(d2[k], dict):
            diffs.update(get_dictionary_diff(d1[k], d2[k], key_path))
        elif d1[k] != d2[k]:
            diffs.add(key_path)

    return diffs


def create_hash_suffix(string_to_hash: str):
    """Create 16digit hash string."""
    return (
        string_to_hash
        if string_to_hash == "HeadNode"
        # A nosec comment is appended to the following line in order to disable the B324 check.
        # The sha1 is used just as a hashing function.
        # [B324:hashlib] Use of weak MD4, MD5, or SHA1 hash for security. Consider usedforsecurity=False
        else sha1(string_to_hash.encode("utf-8")).hexdigest()[:16].capitalize()  # nosec nosemgrep
    )
