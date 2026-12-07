import copy
import json
import os
import pytest
from unittest import mock

from dcicutils.env_utils import EnvUtils

import foursight_core
from foursight_core import check_utils
from foursight_core.app_utils import AppUtilsCore
from foursight_core.check_utils import CheckHandler, locate_check_setup_overlay, merge_check_setup_patch
from foursight_core.environment import Environment
from foursight_core.exceptions import BadCheckSetup
from foursight_core.react.api.checks import Checks


PREFIX = 'foursight-core-overlay-test'
ALIASES = {'fourfront-data': 'data', 'data': 'data', 'fourfront-staging': 'staging', 'staging': 'staging'}
# Each group is one env's (full, short, public) names; see check_setup_overlay_env_names.
ALIAS_GROUPS = [('fourfront-data', 'data'), ('fourfront-staging', 'staging'),
                ('smaht-production', 'production', 'data-public')]
KNOWN_CHECKS = {'check_a': 'mod_a', 'check_b': 'mod_b'}


def canonical(envname):
    return ALIASES.get(envname, envname)


def env_aliases(env):
    for group in ALIAS_GROUPS:
        if env in group:
            return [env] + [name for name in group if name != env]
    return [env]


@pytest.fixture
def aliases():
    with mock.patch.object(check_utils, 'check_setup_overlay_env_names', side_effect=env_aliases) as names:
        yield names


@pytest.fixture
def offline(aliases):
    with mock.patch.object(EnvUtils, 'FOURSIGHT_BUCKET_PREFIX', PREFIX), \
            mock.patch.object(check_utils, 'infer_foursight_from_env', side_effect=lambda envname: canonical(envname)):
        with mock.patch.object(CheckHandler, 'locate_defined_checks', return_value=dict(KNOWN_CHECKS)):
            with mock.patch.dict(os.environ):
                os.environ.pop('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR', None)
                yield


def entry(title, envs=('data',), **extra):
    result = {'title': title, 'group': 'g', 'schedule': {'morning': {env: {} for env in envs}}}
    result.update(extra)
    return result


def write_json(path, data):
    with open(path, 'w') as fp:
        json.dump(data, fp)
    return str(path)


class TestMergePatch:

    def test_rfc7396_semantics(self):
        document = {'a': 'b', 'c': {'d': 'e', 'f': 'g'}, 'list': [1, 2, 3], 'keep': 1}
        patch = {'a': 'z', 'c': {'f': None, 'h': 'i'}, 'list': [9], 'new': {'x': None, 'y': 1}}
        assert merge_check_setup_patch(document, patch) == {
            'a': 'z', 'c': {'d': 'e', 'h': 'i'}, 'list': [9], 'keep': 1, 'new': {'y': 1}
        }

    @pytest.mark.parametrize('document, patch, expected', [
        ({'a': 'b'}, {'a': 'c'}, {'a': 'c'}),
        ({'a': 'b'}, {'b': 'c'}, {'a': 'b', 'b': 'c'}),
        ({'a': 'b'}, {'a': None}, {}),
        ({'a': 'b', 'b': 'c'}, {'a': None}, {'b': 'c'}),
        ({'a': ['b']}, {'a': 'c'}, {'a': 'c'}),
        ({'a': 'c'}, {'a': ['b']}, {'a': ['b']}),
        ({'a': {'b': 'c'}}, {'a': {'b': 'd', 'c': None}}, {'a': {'b': 'd'}}),
        ({'a': [{'b': 'c'}]}, {'a': [1]}, {'a': [1]}),
        (['a', 'b'], ['c', 'd'], ['c', 'd']),
        ({'a': 'b'}, ['c'], ['c']),
        ({'a': 'foo'}, None, None),
        ({'a': 'foo'}, 'bar', 'bar'),
        ({'e': None}, {'a': 1}, {'e': None, 'a': 1}),
        ([1, 2], {'a': 'b', 'c': None}, {'a': 'b'}),
        ({}, {'a': {'bb': {'ccc': None}}}, {'a': {'bb': {}}}),
    ])
    def test_rfc7396_appendix_examples(self, document, patch, expected):
        assert merge_check_setup_patch(document, patch) == expected

    def test_inputs_not_mutated_and_result_not_aliased(self):
        document = {'a': {'b': [1, {'c': 2}]}, 'd': 1}
        patch = {'a': {'e': [3]}, 'd': None}
        document_before, patch_before = copy.deepcopy(document), copy.deepcopy(patch)
        result = merge_check_setup_patch(document, patch)
        assert document == document_before
        assert patch == patch_before
        result['a']['b'][1]['c'] = 99
        result['a']['e'].append(4)
        assert document == document_before
        assert patch == patch_before


class TestOverlayLookup:

    def test_canonical_env_lookup(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        overlay = write_json(tmp_path / 'check_setup.data.json', {})
        assert locate_check_setup_overlay(setup, 'fourfront-data') == overlay
        assert locate_check_setup_overlay(setup, 'data') == overlay
        assert locate_check_setup_overlay(setup, 'staging') is None

    def test_dash_form(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        dashed = write_json(tmp_path / 'check_setup-data.json', {})
        assert locate_check_setup_overlay(setup, 'data') == dashed

    @pytest.mark.parametrize('file_name', ['smaht-production', 'production', 'data-public'])
    @pytest.mark.parametrize('env', ['smaht-production', 'production', 'data-public'])
    def test_any_alias_names_the_overlay(self, tmp_path, offline, file_name, env):
        setup = write_json(tmp_path / 'check_setup.json', {})
        overlay = write_json(tmp_path / f'check_setup.{file_name}.json', {})
        assert locate_check_setup_overlay(setup, env) == overlay

    @pytest.mark.parametrize('env, first, second', [
        ('data', 'check_setup.data.json', 'check_setup-data.json'),  # same alias, both forms
        ('production', 'check_setup.smaht-production.json', 'check_setup.production.json'),  # two aliases
    ])
    def test_two_different_overlays_is_an_error(self, tmp_path, offline, env, first, second):
        setup = write_json(tmp_path / 'check_setup.json', {})
        one = write_json(tmp_path / first, {})
        two = write_json(tmp_path / second, {})
        with pytest.raises(BadCheckSetup) as exc:
            locate_check_setup_overlay(setup, env)
        assert one in str(exc.value) and two in str(exc.value)

    def test_same_file_under_two_aliases_is_not_an_error(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        overlay = write_json(tmp_path / 'check_setup.smaht-production.json', {})
        os.symlink(overlay, tmp_path / 'check_setup.production.json')
        assert locate_check_setup_overlay(setup, 'production') in (
            overlay, str(tmp_path / 'check_setup.production.json'))
        assert locate_check_setup_overlay(setup, 'smaht-production') == overlay

    def test_overlay_for_another_env_is_ignored(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        write_json(tmp_path / 'check_setup.staging.json', {})
        assert locate_check_setup_overlay(setup, 'data') is None

    def test_bare_env_name_is_not_an_overlay(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('base')})
        write_json(tmp_path / 'data.json', {'check_a': None})
        assert locate_check_setup_overlay(setup, 'data') is None
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert 'check_a' in handler.CHECK_SETUP

    def test_empty_overlay_ignored_and_override_dir(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        (tmp_path / 'check_setup.data.json').write_text('')
        assert locate_check_setup_overlay(setup, 'data') is None
        other = tmp_path / 'other'
        other.mkdir()
        overlay = write_json(other / 'check_setup.data.json', {})
        assert locate_check_setup_overlay(setup, 'data', str(other)) == overlay

    @pytest.mark.parametrize('overlay_dir_env', [None, ''])
    def test_app_utils_locator_matches(self, tmp_path, aliases, monkeypatch, overlay_dir_env):
        # Both entry points share one lookup; an unset or empty FOURSIGHT_CHECK_SETUP_OVERLAY_DIR
        # means the setup file's own directory (not the current working directory).
        setup = write_json(tmp_path / 'check_setup.json', {})
        write_json(tmp_path / 'data.json', {})
        elsewhere = tmp_path / 'cwd'
        elsewhere.mkdir()
        write_json(elsewhere / 'check_setup.data.json', {'wrong': 'directory'})
        monkeypatch.chdir(elsewhere)
        if overlay_dir_env is None:
            monkeypatch.delenv('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR', raising=False)
        else:
            monkeypatch.setenv('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR', overlay_dir_env)
        locate = AppUtilsCore._locate_check_setup_overlay_file
        assert locate(None, setup, 'fourfront-data') is None
        overlay = write_json(tmp_path / 'check_setup-data.json', {})
        assert locate(None, setup, 'fourfront-data') == overlay
        overlay_dir = os.environ.get('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR')
        assert locate_check_setup_overlay(setup, 'fourfront-data', overlay_dir) == overlay

    def test_no_overlay_files_skips_env_resolution(self, tmp_path):
        # Regression: resolving env aliases may load env config from S3 and fail (e.g. in the
        # simulated test env); with no overlay file present it must not be attempted at all.
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('base')})
        write_json(tmp_path / 'data.json', {})
        (tmp_path / 'check_setup.data.json').write_text('')

        boom = mock.Mock(side_effect=RuntimeError('env alias resolution attempted'))
        with mock.patch.object(check_utils, 'check_setup_overlay_env_names', boom), \
                mock.patch.object(check_utils, 'infer_foursight_from_env', side_effect=canonical), \
                mock.patch.dict(os.environ):
            os.environ.pop('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR', None)
            assert locate_check_setup_overlay(setup, 'fourfront-data') is None
            assert AppUtilsCore._locate_check_setup_overlay_file(None, setup, 'fourfront-data') is None
            with mock.patch.object(EnvUtils, 'FOURSIGHT_BUCKET_PREFIX', PREFIX), \
                    mock.patch.object(CheckHandler, 'locate_defined_checks', return_value=dict(KNOWN_CHECKS)):
                handler = CheckHandler(PREFIX, check_setup_file=setup, env='fourfront-data',
                                       strict_environment=False)
            assert 'check_a' in handler.CHECK_SETUP
        assert not boom.called

    def test_env_names_are_given_full_short_public_without_duplicates(self):
        with mock.patch.object(check_utils, 'full_env_name', return_value='smaht-production'), \
                mock.patch.object(check_utils, 'short_env_name', return_value='production'), \
                mock.patch.object(check_utils, 'public_env_name', return_value='data'):
            assert check_utils.check_setup_overlay_env_names('data') == ['data', 'smaht-production', 'production']
        with mock.patch.object(check_utils, 'full_env_name', return_value='smaht-wolf'), \
                mock.patch.object(check_utils, 'short_env_name', return_value='wolf'), \
                mock.patch.object(check_utils, 'public_env_name', return_value=None):
            assert check_utils.check_setup_overlay_env_names('smaht-wolf') == ['smaht-wolf', 'wolf']


class TestCheckHandlerOverlays:

    def test_overlay_applied_raw_vs_effective(self, tmp_path, offline):
        base = {'check_a': entry('A'), 'check_b': entry('B')}
        setup = write_json(tmp_path / 'check_setup.json', base)
        write_json(tmp_path / 'check_setup.data.json', {'check_a': {'title': 'A2'}, 'check_b': None})
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='fourfront-data', strict_environment=False)
        assert set(handler.CHECK_SETUP) == {'check_a'}
        assert handler.CHECK_SETUP['check_a']['title'] == 'A2'
        assert handler.CHECK_SETUP['check_a']['schedule']['morning']['data'] == {
            'kwargs': {'primary': True}, 'dependencies': []}
        assert handler.get_check_setup() == handler.CHECK_SETUP
        assert handler.get_check_setup(raw=True) == base
        handler.get_check_setup(raw=True)['check_a']['title'] = 'mutated'
        assert handler.CHECK_SETUP_RAW == base

    def test_no_overlay_is_backward_compatible(self, tmp_path, offline):
        base = {'check_a': entry('A')}
        setup = write_json(tmp_path / 'check_setup.json', base)
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert handler.CHECK_SETUP_SOURCE == setup
        assert handler.get_check_setup(raw=True) == base
        assert handler.CHECK_SETUP['check_a']['title'] == 'A'

    def test_explicit_overlay_file(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A')})
        overlay = write_json(tmp_path / 'custom.json', {'check_a': {'group': 'other'}})
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data',
                               check_setup_overlay_file=overlay, strict_environment=False)
        assert handler.CHECK_SETUP['check_a']['group'] == 'other'

    def test_env_marker_expanded_after_merge(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A', envs=('<env-name>',))})
        write_json(tmp_path / 'check_setup.data.json', {'check_b': entry('B', envs=('<env-name>',))})
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert list(handler.CHECK_SETUP['check_b']['schedule']['morning']) == ['data']
        assert list(handler.get_check_setup(raw=True)['check_a']['schedule']['morning']) == ['<env-name>']

    def test_source_aware_error_for_overlay(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A')})
        overlay = write_json(tmp_path / 'check_setup.data.json', {'not_a_check': entry('X')})
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert 'not_a_check' in str(exc.value)
        assert setup in str(exc.value) and overlay in str(exc.value)

    def test_source_aware_error_for_base(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': {'title': 'A'}})
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert f'(source: {setup})' in str(exc.value)

    def test_dependencies_validated_against_merged_setup(self, tmp_path, offline):
        # Regression: validating dependencies used to read self.CHECK_SETUP before it was assigned.
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A')})
        write_json(tmp_path / 'check_setup.data.json', {
            'check_b': {'title': 'B', 'group': 'g',
                        'schedule': {'morning': {'data': {'dependencies': ['check_a']}}}}})
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert handler.CHECK_SETUP['check_b']['schedule']['morning']['data']['dependencies'] == ['check_a']
        assert handler.get_checks_within_schedule('morning') == ['check_a', 'check_b']

    def test_dependency_removed_by_overlay_is_rejected(self, tmp_path, offline):
        base = {'check_a': entry('A'),
                'check_b': {'title': 'B', 'group': 'g',
                            'schedule': {'morning': {'data': {'dependencies': ['check_a']}}}}}
        setup = write_json(tmp_path / 'check_setup.json', base)
        write_json(tmp_path / 'check_setup.data.json', {'check_a': None})
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert 'dependency "check_a"' in str(exc.value)

    def test_malformed_overlay_names_file(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A')})
        overlay = tmp_path / 'check_setup.data.json'
        overlay.write_text('{not json')
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, env='data')
        assert str(overlay) in str(exc.value)


class TestValidationModes:

    def test_strict_environment_is_default(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A', envs=('nonexistent',))})
        with mock.patch.object(Environment, 'is_valid_environment_name', return_value=False) as valid:
            with pytest.raises(BadCheckSetup) as exc:
                CheckHandler(PREFIX, check_setup_file=setup, env='data')
        assert 'is not an existing environment' in str(exc.value)
        assert valid.called

    def test_offline_validation_skips_environment_service(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('A', envs=('nonexistent',))})
        with mock.patch.object(Environment, 'is_valid_environment_name',
                               side_effect=AssertionError('environment service contacted')):
            handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert 'check_a' in handler.CHECK_SETUP

    def test_offline_validation_still_checks_names(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {'missing_check': entry('A')})
        with pytest.raises(BadCheckSetup) as exc:
            CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        assert 'does not have a proper check function defined' in str(exc.value)

    def test_validate_check_names(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        handler = CheckHandler(PREFIX, check_setup_file=setup, strict_environment=False)
        assert handler.validate_check_names({'check_a': {}}) == {'check_a': {}}
        with pytest.raises(BadCheckSetup):
            handler.validate_check_names({'bogus': {}})


class TestConsumers:

    def test_checks_raw_is_effective_setup_with_overlay(self, tmp_path, offline):
        base = {'check_a': entry('A'), 'check_b': entry('B')}
        setup = write_json(tmp_path / 'check_setup.json', base)
        write_json(tmp_path / 'check_setup.data.json', {'check_a': {'title': 'A2'}, 'check_b': None})
        handler = CheckHandler(PREFIX, check_setup_file=setup, env='data', strict_environment=False)
        checks = Checks.from_check_handler(handler, envs=None)
        raw = checks.get_checks_raw()
        assert raw == handler.CHECK_SETUP
        assert set(raw) == {'check_a'}
        assert raw['check_a']['title'] == 'A2'
        assert raw['check_a']['schedule']['morning']['data'] == {'kwargs': {'primary': True}, 'dependencies': []}
        assert checks.get_checks_base() == base

    def test_checks_without_base_defaults_to_effective(self):
        setup = {'check_a': {'title': 'A'}}
        checks = Checks(setup, envs=None)
        assert checks.get_checks_raw() == setup
        assert checks.get_checks_base() == setup


class TestPackaging:

    def test_packaged_default_check_setup_loads_without_overlay(self, offline):
        packaged = os.path.join(os.path.dirname(foursight_core.__file__), 'check_setup.json')
        assert os.path.isfile(packaged)
        assert locate_check_setup_overlay(packaged, 'data') is None
        handler = CheckHandler(PREFIX, check_setup_file=packaged, env='data')
        assert handler.CHECK_SETUP_SOURCE == packaged
        assert handler.get_check_setup(raw=True) == handler.get_check_setup()
