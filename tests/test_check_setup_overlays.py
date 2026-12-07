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
KNOWN_CHECKS = {'check_a': 'mod_a', 'check_b': 'mod_b'}


def canonical(envname):
    return ALIASES.get(envname, envname)


@pytest.fixture
def offline():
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

    def test_rfc7386_semantics(self):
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
    def test_rfc7386_appendix_examples(self, document, patch, expected):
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

    def test_dash_form_and_precedence(self, tmp_path, offline):
        setup = write_json(tmp_path / 'check_setup.json', {})
        dashed = write_json(tmp_path / 'check_setup-data.json', {})
        assert locate_check_setup_overlay(setup, 'data') == dashed
        dotted = write_json(tmp_path / 'check_setup.data.json', {})
        assert locate_check_setup_overlay(setup, 'data') == dotted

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

    def test_app_utils_locator_matches(self, tmp_path):
        setup = write_json(tmp_path / 'check_setup.json', {})
        write_json(tmp_path / 'data.json', {})
        with mock.patch('dcicutils.env_utils.infer_foursight_from_env', side_effect=lambda envname: canonical(envname)):
            with mock.patch.dict(os.environ):
                os.environ.pop('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR', None)
                locate = AppUtilsCore._locate_check_setup_overlay_file
                assert locate(None, setup, 'fourfront-data') is None
                overlay = write_json(tmp_path / 'check_setup-data.json', {})
                assert locate(None, setup, 'fourfront-data') == overlay

    def test_no_overlay_files_skips_env_resolution(self, tmp_path):
        # Regression: env canonicalization may load env config from S3 and fail (e.g. in the
        # simulated test env); with no overlay file present it must not be attempted at all.
        setup = write_json(tmp_path / 'check_setup.json', {'check_a': entry('base')})
        write_json(tmp_path / 'data.json', {})
        (tmp_path / 'check_setup.data.json').write_text('')

        def resolve(envname):
            if envname == 'fourfront-data':  # only the overlay lookup resolves the handler env
                raise RuntimeError('env resolution attempted')
            return canonical(envname)

        boom = mock.Mock(side_effect=resolve)
        with mock.patch.object(check_utils, 'infer_foursight_from_env', boom), \
                mock.patch('dcicutils.env_utils.infer_foursight_from_env', boom), \
                mock.patch.dict(os.environ):
            os.environ.pop('FOURSIGHT_CHECK_SETUP_OVERLAY_DIR', None)
            assert locate_check_setup_overlay(setup, 'fourfront-data') is None
            assert AppUtilsCore._locate_check_setup_overlay_file(None, setup, 'fourfront-data') is None
            with mock.patch.object(EnvUtils, 'FOURSIGHT_BUCKET_PREFIX', PREFIX), \
                    mock.patch.object(CheckHandler, 'locate_defined_checks', return_value=dict(KNOWN_CHECKS)):
                handler = CheckHandler(PREFIX, check_setup_file=setup, env='fourfront-data',
                                       strict_environment=False)
            assert 'check_a' in handler.CHECK_SETUP
        assert mock.call(envname='fourfront-data') not in boom.call_args_list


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
