import hashlib
import importlib
import json
import os
import sys
import pytest
from unittest import mock

from dcicutils.env_utils import EnvUtils

from foursight_core import check_setup_resolver as resolver
from foursight_core import app_utils as app_utils_module
from foursight_core import check_utils
from foursight_core.app_utils import AppUtilsCore
from foursight_core.check_utils import CheckHandler
from foursight_core.environment import Environment
from foursight_core.exceptions import BadCheckSetup


PREFIX = 'foursight-core-resolver-test'
KNOWN_CHECKS = {'check_a': 'mod_a', 'check_b': 'mod_b'}


def entry(title, envs=('data',), **extra):
    result = {'title': title, 'group': 'g', 'schedule': {'morning': {env: {} for env in envs}}}
    result.update(extra)
    return result


def write_json(path, data):
    with open(path, 'w') as fp:
        json.dump(data, fp)
    return str(path)


@pytest.fixture
def offline():
    """
    No AWS and no env configuration: no foursight bucket prefix is declared, known check functions are
    stubbed, and env-service calls fail loudly if attempted.
    """
    with mock.patch.object(EnvUtils, 'FOURSIGHT_BUCKET_PREFIX', None), \
            mock.patch.dict(os.environ), \
            mock.patch.object(CheckHandler, 'locate_defined_checks', return_value=dict(KNOWN_CHECKS)), \
            mock.patch.object(check_utils, 'infer_foursight_from_env',
                              side_effect=AssertionError('env service contacted')), \
            mock.patch.object(Environment, 'is_valid_environment_name',
                              side_effect=AssertionError('env service contacted')):
        for name in ('GLOBAL_ENV_BUCKET', 'GLOBAL_BUCKET_ENV', 'IDENTITY'):
            os.environ.pop(name, None)
        yield


@pytest.fixture
def app_package(tmp_path, monkeypatch):
    """A throwaway installed app package; returns (package name, its check_setups dir)."""
    name = f'fake_app_{abs(hash(str(tmp_path))) % 10 ** 8}'
    package_dir = tmp_path / 'site' / name
    (package_dir / resolver.CHECK_SETUPS_DIR).mkdir(parents=True)
    (package_dir / '__init__.py').write_text('raise RuntimeError("resolving must not import the app package")\n')
    monkeypatch.syspath_prepend(str(tmp_path / 'site'))
    importlib.invalidate_caches()
    monkeypatch.delenv(resolver.NAME_ENV_VAR, raising=False)
    monkeypatch.delenv(resolver.FILE_ENV_VAR, raising=False)
    yield name, package_dir / resolver.CHECK_SETUPS_DIR
    sys.modules.pop(name, None)


class TestSelection:

    def test_lists_account_files(self, app_package):
        package, setups = app_package
        dev = write_json(setups / 'smaht-dev.json', {'check_a': entry('A')})
        prod = write_json(setups / 'smaht-prod.json', {'check_a': entry('A')})
        (setups / 'notes.txt').write_text('not a check setup')
        assert resolver.account_check_setup_files(package) == {'smaht-dev': dev, 'smaht-prod': prod}

    def test_named_file(self, app_package):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {})
        prod = write_json(setups / 'smaht-prod.json', {})
        assert resolver.select_check_setup(package, name='smaht-prod') == (prod, 'smaht-prod', False)

    def test_unknown_name_lists_available(self, app_package):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {})
        write_json(setups / 'smaht-prod.json', {})
        with pytest.raises(BadCheckSetup) as exc:
            resolver.select_check_setup(package, name='smaht-wolf')
        assert 'smaht-dev, smaht-prod' in str(exc.value)

    def test_single_file_needs_no_name(self, app_package):
        package, setups = app_package
        only = write_json(setups / 'fourfront.json', {})
        assert resolver.select_check_setup(package) == (only, 'fourfront', False)

    def test_several_files_need_a_name(self, app_package):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {})
        write_json(setups / 'smaht-prod.json', {})
        with pytest.raises(BadCheckSetup) as exc:
            resolver.select_check_setup(package)
        assert 'say which one' in str(exc.value)

    def test_no_account_files_is_an_error(self, app_package):
        package, _ = app_package
        with pytest.raises(BadCheckSetup) as exc:
            resolver.select_check_setup(package)
        assert 'no account check setup files' in str(exc.value)

    def test_alternate_file_wins(self, app_package, tmp_path):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {})
        alternate = write_json(tmp_path / 'trial.json', {})
        assert resolver.select_check_setup(package, name='smaht-dev', alternate_file=alternate) == \
            (alternate, 'smaht-dev', True)

    def test_missing_alternate_file(self, app_package, tmp_path):
        package, _ = app_package
        with pytest.raises(BadCheckSetup):
            resolver.select_check_setup(package, alternate_file=str(tmp_path / 'nope.json'))

    def test_package_not_installed(self):
        with pytest.raises(BadCheckSetup) as exc:
            resolver.account_check_setup_files('no_such_foursight_app_package')
        assert 'not installed' in str(exc.value)


class TestFileChecks:

    @pytest.mark.parametrize('content', [
        {'check_a': entry('A', envs=('<env-name>',))},  # as a schedule env key
        {'check_a': entry('A', display=['<env-name>'])},  # as a value
    ])
    def test_env_name_marker_rejected(self, tmp_path, content):
        path = write_json(tmp_path / 'x.json', content)
        with pytest.raises(BadCheckSetup) as exc:
            resolver.load_check_setup_file(path)
        assert '<env-name>' in str(exc.value) and 'literally' in str(exc.value)

    @pytest.mark.parametrize('content', [{}, [], 'text'])
    def test_must_be_non_empty_object(self, tmp_path, content):
        path = write_json(tmp_path / 'x.json', content)
        with pytest.raises(BadCheckSetup):
            resolver.load_check_setup_file(path)

    def test_malformed_json_names_file(self, tmp_path):
        path = tmp_path / 'x.json'
        path.write_text('{not json')
        with pytest.raises(BadCheckSetup) as exc:
            resolver.load_check_setup_file(str(path))
        assert str(path) in str(exc.value)


class TestResolve:

    def test_copies_bytes_and_writes_sidecar(self, app_package, tmp_path, offline):
        package, setups = app_package
        source = setups / 'smaht-dev.json'
        source.write_text('{"check_a": {"title": "A", "group": "g",\n  "schedule": {"morning": {"smaht-wolf": {}}}}}\n')
        out = tmp_path / 'out' / 'check_setup.json'
        result = resolver.resolve_check_setup(package, out_path=str(out), name='smaht-dev', log=lambda _: None)
        assert out.read_bytes() == source.read_bytes()
        meta = json.loads((tmp_path / 'out' / 'check_setup.json.meta.json').read_text())
        assert meta['name'] == 'smaht-dev' and meta['alternate'] is False and meta['package'] == package
        assert meta['source'] == str(source) and meta['checks'] == 1 and meta['envs_checked'] is False
        assert meta['sha256'] == hashlib.sha256(source.read_bytes()).hexdigest()
        assert result['summary'] == {'smaht-wolf': {'morning': ['check_a']}}

    def test_dry_run_writes_nothing(self, app_package, tmp_path, offline):
        package, setups = app_package
        write_json(setups / 'fourfront.json', {'check_a': entry('A'), 'check_b': entry('B', envs=('data', 'hotseat'))})
        out = tmp_path / 'check_setup.json'
        result = resolver.resolve_check_setup(package, out_path=str(out), dry_run=True, log=lambda _: None)
        assert not out.exists()
        assert result['summary'] == {'data': {'morning': ['check_a', 'check_b']}, 'hotseat': {'morning': ['check_b']}}

    def test_invalid_check_fails_before_writing(self, app_package, tmp_path, offline):
        package, setups = app_package
        source = write_json(setups / 'smaht-dev.json', {'not_a_check': entry('X')})
        out = tmp_path / 'check_setup.json'
        with pytest.raises(BadCheckSetup) as exc:
            resolver.resolve_check_setup(package, out_path=str(out), name='smaht-dev', log=lambda _: None)
        assert 'not_a_check' in str(exc.value) and source in str(exc.value)
        assert not out.exists()

    def test_alternate_file_warns_and_is_recorded(self, app_package, tmp_path, offline):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A')})
        alternate = write_json(tmp_path / 'trial.json', {'check_b': entry('B')})
        out = tmp_path / 'check_setup.json'
        lines = []
        resolver.resolve_check_setup(package, out_path=str(out), name='smaht-dev', alternate_file=alternate,
                                     log=lines.append)
        assert any('ALTERNATE' in line for line in lines) and any(alternate in line for line in lines)
        meta = json.loads((tmp_path / 'check_setup.json.meta.json').read_text())
        assert meta['alternate'] is True and meta['source'] == alternate and meta['git_state']
        assert json.loads(out.read_text()) == {'check_b': entry('B')}

    def test_check_envs_checks_against_account(self, app_package, tmp_path):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A', envs=('data',))})
        with mock.patch.object(EnvUtils, 'FOURSIGHT_BUCKET_PREFIX', PREFIX), \
                mock.patch.object(CheckHandler, 'locate_defined_checks', return_value=dict(KNOWN_CHECKS)), \
                mock.patch('dcicutils.secrets_utils.assumed_identity') as assumed, \
                mock.patch.object(EnvUtils, 'init'), \
                mock.patch.object(check_utils, 'infer_foursight_from_env', side_effect=lambda envname: envname), \
                mock.patch.object(Environment, 'is_valid_environment_name', return_value=False):
            with pytest.raises(BadCheckSetup) as exc:
                resolver.resolve_check_setup(package, out_path=str(tmp_path / 'c.json'), check_envs=True,
                                             identity='SomeIdentity', log=lambda _: None)
        assert 'is not an existing environment' in str(exc.value)
        assert assumed.call_args.kwargs['identity_name'] == 'SomeIdentity'

    def test_offline_loads_identity_settings_for_check_import(self, app_package, tmp_path, offline, monkeypatch):
        # Some apps' check modules (foursight-smaht via tibanna) need GLOBAL_ENV_BUCKET to import.
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A')})
        monkeypatch.setenv('IDENTITY', 'SomeIdentity')
        seen = []

        def locate():
            seen.append(os.environ.get('GLOBAL_ENV_BUCKET'))
            return dict(KNOWN_CHECKS)

        with mock.patch('dcicutils.secrets_utils.get_identity_secrets',
                        return_value={'GLOBAL_ENV_BUCKET': 'some-envs'}) as secrets, \
                mock.patch.object(CheckHandler, 'locate_defined_checks', side_effect=locate):
            resolver.resolve_check_setup(package, out_path=str(tmp_path / 'c.json'), log=lambda _: None)
        assert secrets.call_args.kwargs['identity_name'] == 'SomeIdentity'
        assert seen == ['some-envs'] and 'GLOBAL_ENV_BUCKET' not in os.environ

    def test_offline_without_identity_loads_nothing(self, app_package, tmp_path, offline):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A')})
        with mock.patch('dcicutils.secrets_utils.get_identity_secrets',
                        side_effect=AssertionError('secrets read')):
            resolver.resolve_check_setup(package, out_path=str(tmp_path / 'c.json'), log=lambda _: None)

    def test_output_path_required_unless_dry_run(self, app_package):
        package, _ = app_package
        with pytest.raises(BadCheckSetup):
            resolver.resolve_check_setup(package)


class TestCommandLine:

    def test_name_from_environment(self, app_package, tmp_path, offline, monkeypatch, capsys):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A', envs=('smaht-wolf',))})
        write_json(setups / 'smaht-prod.json', {'check_b': entry('B')})
        monkeypatch.setenv(resolver.NAME_ENV_VAR, 'smaht-prod')
        resolver.main(['--package', package, '--dry-run'])
        assert 'data:' in capsys.readouterr().out

    def test_file_from_environment_beats_name_from_environment(self, app_package, tmp_path, offline, monkeypatch):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A')})
        alternate = write_json(tmp_path / 'trial.json', {'check_b': entry('B')})
        monkeypatch.setenv(resolver.NAME_ENV_VAR, 'smaht-dev')
        monkeypatch.setenv(resolver.FILE_ENV_VAR, alternate)
        out = tmp_path / 'check_setup.json'
        resolver.main(['--package', package, '--out', str(out)])
        assert json.loads(out.read_text()) == {'check_b': entry('B')}

    def test_explicit_name_ignores_environment(self, app_package, tmp_path, offline, monkeypatch):
        package, setups = app_package
        write_json(setups / 'smaht-dev.json', {'check_a': entry('A')})
        monkeypatch.setenv(resolver.FILE_ENV_VAR, str(tmp_path / 'missing.json'))
        out = tmp_path / 'check_setup.json'
        resolver.main(['--package', package, '--name', 'smaht-dev', '--out', str(out)])
        assert json.loads(out.read_text()) == {'check_a': entry('A')}

    def test_error_exits_nonzero(self, app_package, capsys):
        package, _ = app_package
        with pytest.raises(SystemExit) as exc:
            resolver.main(['--package', package, '--dry-run'])
        assert exc.value.code == 1
        assert 'ERROR' in capsys.readouterr().err


class TestCheckHandlerValidation:

    def test_strict_environment_is_default(self, tmp_path):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A', envs=('nonexistent',))})
        with mock.patch.object(EnvUtils, 'FOURSIGHT_BUCKET_PREFIX', PREFIX), \
                mock.patch.object(CheckHandler, 'locate_defined_checks', return_value=dict(KNOWN_CHECKS)), \
                mock.patch.object(check_utils, 'infer_foursight_from_env', side_effect=lambda envname: envname), \
                mock.patch.object(Environment, 'is_valid_environment_name', return_value=False):
            with pytest.raises(BadCheckSetup) as exc:
                CheckHandler(PREFIX, check_setup_file=setup, env='data')
        assert 'is not an existing environment' in str(exc.value)
        assert f'(source: {setup})' in str(exc.value)

    def test_not_strict_never_contacts_env_service(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A', envs=('nonexistent',))})
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert handler.CHECK_SETUP['check_a']['schedule']['morning']['nonexistent'] == {
            'kwargs': {'primary': True}, 'dependencies': []}

    def test_not_strict_still_checks_names(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'missing_check': entry('A')})
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, strict_environment=False)
        assert 'does not have a proper check function defined' in str(exc.value)

    def test_validate_check_names(self, tmp_path, offline):
        handler = CheckHandler(PREFIX, check_setup_file=write_json(tmp_path / 'c.json', {}), strict_environment=False)
        assert handler.validate_check_names({'check_a': {}}) == {'check_a': {}}
        with pytest.raises(BadCheckSetup):
            handler.validate_check_names({'bogus': {}})

    def test_dependencies_checked_against_setup_being_validated(self, tmp_path, offline):
        # Dependencies are checked against the setup being validated, not self.CHECK_SETUP.
        setup = write_json(tmp_path / 'c.json', {
            'check_a': entry('A'),
            'check_b': {'title': 'B', 'group': 'g', 'schedule': {'morning': {'data': {'dependencies': ['check_a']}}}}})
        handler = CheckHandler(PREFIX, check_setup_file=setup, strict_environment=False)
        assert handler.CHECK_SETUP['check_b']['schedule']['morning']['data']['dependencies'] == ['check_a']

    def test_dependency_on_check_outside_schedule_rejected(self, tmp_path, offline):
        setup = write_json(tmp_path / 'c.json', {
            'check_b': {'title': 'B', 'group': 'g', 'schedule': {'morning': {'data': {'dependencies': ['check_a']}}}}})
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, strict_environment=False)
        assert 'dependency "check_a"' in str(exc.value)


class TestMissingCheckSetupIsLoud:
    # The module logger is patched directly: other tests reconfigure logging, so caplog is unreliable
    # in the full suite.

    def test_core_placeholder_logs_error(self):
        app = AppUtilsCore.__new__(AppUtilsCore)
        app.package_name = 'foursight_core'
        with mock.patch.dict(os.environ), mock.patch.object(app_utils_module.logger, 'error') as error:
            os.environ.pop('FOURSIGHT_CHECK_SETUP_DIR', None)
            located = app._locate_check_setup_file()
        assert located == os.path.join(os.path.dirname(check_utils.__file__), 'check_setup.json')
        assert error.called and 'Foursight will have no checks' in error.call_args.args[0]

    def test_app_check_setup_does_not_log_error(self, tmp_path):
        app = AppUtilsCore.__new__(AppUtilsCore)
        app.package_name = 'foursight_core'
        write_json(tmp_path / 'check_setup.json', {'check_a': entry('A')})
        with mock.patch.dict(os.environ, {'FOURSIGHT_CHECK_SETUP_DIR': str(tmp_path)}), \
                mock.patch.object(app_utils_module.logger, 'error') as error:
            located = app._locate_check_setup_file()
        assert located == str(tmp_path / 'check_setup.json')
        assert not error.called
