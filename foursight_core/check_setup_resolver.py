"""
Resolve a Foursight app's per-account check setup into the check_setup.json that a deployment
(or a local run) uses.

Each Foursight app package (e.g. chalicelib_smaht) keeps one complete, tracked check setup file per
AWS account in its ``check_setups/`` directory, named ``<name>.json`` (e.g. ``smaht-dev.json``,
``smaht-prod.json``). Each file names only the portal envs of its own account, literally; the
``<env-name>`` placeholder is not allowed. Resolving copies the selected file, byte for byte, to an
untracked output path (e.g. 4dn-cloud-infra's ``vendor/check_setup.json``, or ``chalicelib_local/
check_setup.json`` for ``chalice local``) after validating it, and writes a provenance sidecar next to it.

Selection: an alternate file path (for testing) wins over a name; with neither, an app that has exactly
one account file uses it. The same code serves provisioning and local runs.
"""

import argparse
import datetime
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections import namedtuple
from typing import Dict, Optional

from .exceptions import BadCheckSetup


CHECK_SETUPS_DIR = 'check_setups'
ENV_NAME_MARKER = '<env-name>'
SIDECAR_SUFFIX = '.meta.json'
NAME_ENV_VAR = 'FOURSIGHT_CHECK_SETUP_NAME'
FILE_ENV_VAR = 'FOURSIGHT_CHECK_SETUP_FILE'

CheckSetupSource = namedtuple('CheckSetupSource', ['path', 'name', 'alternate'])


def package_directory(package: str) -> str:
    """Return the directory of an installed app package without importing it."""
    try:
        spec = importlib.util.find_spec(package)  # a top-level package is located, not imported
    except (ImportError, ValueError):
        spec = None
    if spec is None or not spec.submodule_search_locations:
        raise BadCheckSetup(f'Foursight app package "{package}" is not installed.')
    return list(spec.submodule_search_locations)[0]


def account_check_setup_files(package: str) -> Dict[str, str]:
    """Return {name: path} for the account check setup files of the given app package."""
    directory = os.path.join(package_directory(package), CHECK_SETUPS_DIR)
    if not os.path.isdir(directory):
        return {}
    return {os.path.splitext(file_name)[0]: os.path.join(directory, file_name)
            for file_name in sorted(os.listdir(directory))
            if file_name.endswith('.json') and os.path.isfile(os.path.join(directory, file_name))}


def select_check_setup(package: str, name: Optional[str] = None,
                       alternate_file: Optional[str] = None) -> CheckSetupSource:
    """Choose the check setup file to resolve: an alternate file, a named account file, or the only one."""
    if alternate_file:
        if not os.path.isfile(alternate_file):
            raise BadCheckSetup(f'Alternate check setup file not found: {alternate_file}')
        return CheckSetupSource(os.path.abspath(alternate_file), name, True)
    files = account_check_setup_files(package)
    if not files:
        raise BadCheckSetup(f'Foursight app package "{package}" has no account check setup files'
                            f' ({CHECK_SETUPS_DIR}/<name>.json).')
    if name:
        if name not in files:
            raise BadCheckSetup(f'No account check setup named "{name}" in {package}.'
                                f' Available: {", ".join(files)}.')
        return CheckSetupSource(files[name], name, False)
    if len(files) == 1:
        (only_name, only_path), = files.items()
        return CheckSetupSource(only_path, only_name, False)
    raise BadCheckSetup(f'{package} has several account check setups ({", ".join(files)});'
                        f' say which one to use.')


def _find_env_name_marker(value, path=''):
    if isinstance(value, dict):
        for key, item in value.items():
            if ENV_NAME_MARKER in str(key):
                return f'{path}/{key}'
            found = _find_env_name_marker(item, f'{path}/{key}')
            if found:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found = _find_env_name_marker(item, f'{path}[{index}]')
            if found:
                return found
    elif isinstance(value, str) and ENV_NAME_MARKER in value:
        return path
    return None


def load_check_setup_file(path: str) -> dict:
    """Load and sanity-check an account check setup file (JSON object, non-empty, literal env names)."""
    try:
        with open(path, 'r') as fp:
            check_setup = json.load(fp)
    except (OSError, ValueError) as e:
        raise BadCheckSetup(f'Unable to load check setup file {path}: {e}') from e
    if not isinstance(check_setup, dict) or not check_setup:
        raise BadCheckSetup(f'Check setup file {path} must be a non-empty JSON object of checks.')
    marker_at = _find_env_name_marker(check_setup)
    if marker_at:
        raise BadCheckSetup(f'Check setup file {path} uses the {ENV_NAME_MARKER} placeholder at {marker_at};'
                            f' account check setups must name their envs literally.')
    return check_setup


def validate_check_setup_file(package: str, path: str, check_envs: bool = False,
                              identity: Optional[str] = None, foursight_prefix: Optional[str] = None) -> dict:
    """
    Validate a check setup file against the app package's checks and return the validated setup.

    Without check_envs, structure, check names and dependencies are checked with no env configuration
    or env-service calls. Checking names imports the app's check modules, and some apps' modules need
    AWS credentials and GLOBAL_ENV_BUCKET just to import (e.g. foursight-smaht, through tibanna); if
    GLOBAL_ENV_BUCKET isn't set and an identity is available, the identity's settings are loaded for
    the import. With check_envs, schedule
    env names are also checked against the account's global env bucket, which needs AWS credentials
    and a Foursight identity (the identity argument or IDENTITY).
    """
    from .check_utils import CheckHandler  # deferred: importing check_utils pulls in boto3/dcicutils
    load_check_setup_file(path)
    from dcicutils.secrets_utils import assumed_identity
    if not check_envs:
        # Offline, no Environment is built, so the prefix is only a label. Some apps' check modules read
        # the identity's settings at import (foursight-smaht, through tibanna, needs GLOBAL_ENV_BUCKET), so
        # when an identity is available and GLOBAL_ENV_BUCKET isn't set, load them; otherwise this is a no-op.
        prefix = foursight_prefix or package
        identity = identity or os.environ.get('IDENTITY')
        with assumed_identity(identity_name=identity, only_if=bool(identity), only_if_missing='GLOBAL_ENV_BUCKET'):
            return CheckHandler(prefix, package, path, env=None, strict_environment=False).CHECK_SETUP
    from dcicutils.env_utils import EnvUtils
    from .environment import get_foursight_bucket_prefix
    with assumed_identity(identity_name=identity or os.environ.get('IDENTITY'), require_identity=True):
        EnvUtils.init()
        # Use the account's declared prefix, so Environment doesn't log a mismatch.
        prefix = foursight_prefix or get_foursight_bucket_prefix()
        return CheckHandler(prefix, package, path, env=None, strict_environment=True).CHECK_SETUP


def git_state(path: str) -> str:
    """Describe whether a file is committed, modified, untracked or outside a git repository."""
    directory, file_name = os.path.split(os.path.abspath(path))
    try:
        tracked = subprocess.run(['git', '-C', directory, 'ls-files', '--error-unmatch', file_name],
                                 capture_output=True, text=True, timeout=10)
        if tracked.returncode != 0:
            inside = subprocess.run(['git', '-C', directory, 'rev-parse', '--is-inside-work-tree'],
                                    capture_output=True, text=True, timeout=10)
            return 'untracked in git' if inside.returncode == 0 else 'not in a git repository'
        status = subprocess.run(['git', '-C', directory, 'status', '--porcelain', '--', file_name],
                                capture_output=True, text=True, timeout=10)
        return 'modified, not committed' if status.stdout.strip() else 'committed'
    except (OSError, subprocess.SubprocessError):
        return 'git state unknown'


def package_version(package: str) -> Optional[str]:
    """Return the installed distribution version providing the given top-level package, if known."""
    try:
        for distribution in importlib.metadata.packages_distributions().get(package, []):
            return importlib.metadata.version(distribution)
    except Exception:  # metadata problems must never break resolution
        pass
    return None


def summarize_check_setup(check_setup: dict) -> Dict[str, Dict[str, list]]:
    """Return {env: {schedule: [check names]}} for a check setup (for previews)."""
    summary = {}
    for check_name, detail in sorted(check_setup.items()):
        for schedule_name, envs in sorted((detail.get('schedule') or {}).items()):
            for env in envs:
                summary.setdefault(env, {}).setdefault(schedule_name, []).append(check_name)
    return summary


def sidecar_path(out_path: str) -> str:
    return f'{out_path}{SIDECAR_SUFFIX}'


def resolve_check_setup(package: str, out_path: Optional[str] = None, name: Optional[str] = None,
                        alternate_file: Optional[str] = None, check_envs: bool = False,
                        identity: Optional[str] = None, dry_run: bool = False,
                        foursight_prefix: Optional[str] = None, log=print) -> dict:
    """
    Select, validate and write the check setup for one deployment or local run.

    Writes out_path (a byte-for-byte copy of the selected file) and its sidecar (out_path + .meta.json),
    unless dry_run. Returns the sidecar content, plus 'summary' ({env: {schedule: [checks]}}).
    Raises BadCheckSetup on any problem, before anything is written.
    """
    if not dry_run and not out_path:
        raise BadCheckSetup('An output path is required unless this is a dry run.')
    source = select_check_setup(package, name=name, alternate_file=alternate_file)
    state = git_state(source.path) if source.alternate else None
    if source.alternate:
        log('*' * 78)
        log(f'WARNING: using an ALTERNATE check setup file, not a tracked {package} account check setup:')
        log(f'    {source.path} ({state})')
        log('*' * 78)
    validated = validate_check_setup_file(package, source.path, check_envs=check_envs, identity=identity,
                                          foursight_prefix=foursight_prefix)
    with open(source.path, 'rb') as fp:
        sha256 = hashlib.sha256(fp.read()).hexdigest()
    meta = {
        'name': source.name,
        'source': source.path,
        'alternate': source.alternate,
        'package': package,
        'package_version': package_version(package),
        'sha256': sha256,
        'checks': len(validated),
        'envs_checked': check_envs,
        'resolved_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
    }
    if source.alternate:
        meta['git_state'] = state
    log(f'Check setup: {source.name or "(alternate)"} from {source.path}: {len(validated)} checks'
        f'{", env names checked against the account" if check_envs else ""}.')
    if not dry_run:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        shutil.copyfile(source.path, out_path)
        with open(sidecar_path(out_path), 'w') as fp:
            json.dump(meta, fp, indent=2)
            fp.write('\n')
        log(f'Wrote {out_path} and {sidecar_path(out_path)}.')
    return dict(meta, summary=summarize_check_setup(validated))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Resolve a Foursight app\'s account check setup into the check_setup.json a deployment'
                    ' or local run uses. Selection: --file, else --name, else $' + FILE_ENV_VAR +
                    ', else $' + NAME_ENV_VAR + ', else the app\'s only account check setup.')
    parser.add_argument('--package', required=True, help='app package, e.g. chalicelib_smaht')
    which = parser.add_mutually_exclusive_group()
    which.add_argument('--name', help='account check setup name, e.g. smaht-dev')
    which.add_argument('--file', help='alternate check setup file to use instead (for testing)')
    parser.add_argument('--out', help='output path, e.g. chalicelib_local/check_setup.json')
    parser.add_argument('--check-envs', action='store_true',
                        help='also check env names against the account (needs AWS credentials and IDENTITY)')
    parser.add_argument('--identity', help='Foursight identity (secret name) for --check-envs; default $IDENTITY')
    parser.add_argument('--dry-run', action='store_true', help='validate and show the checks per env; write nothing')
    args = parser.parse_args(argv)
    name, alternate_file = args.name, args.file
    if not name and not alternate_file:
        alternate_file = os.environ.get(FILE_ENV_VAR) or None
        name = None if alternate_file else (os.environ.get(NAME_ENV_VAR) or None)
    try:
        result = resolve_check_setup(args.package, out_path=args.out, name=name, alternate_file=alternate_file,
                                     check_envs=args.check_envs, identity=args.identity, dry_run=args.dry_run)
    except BadCheckSetup as e:
        print(f'ERROR: {e}', file=sys.stderr)
        sys.exit(1)
    if args.dry_run:
        for env, schedules in result['summary'].items():
            print(f'{env}:')
            for schedule_name, checks in schedules.items():
                print(f'  {schedule_name}: {", ".join(checks)}')


if __name__ == '__main__':
    main()
