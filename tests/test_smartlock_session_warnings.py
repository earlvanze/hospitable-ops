"""Exercise credential selection and preventive alerts without live API calls."""
import base64
from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / 'scripts/check_smartlock_health.py'
SPEC = importlib.util.spec_from_file_location('smartlock_health_under_test', SOURCE)
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
NOW = 2_000_000_000


def token(exp):
    payload = base64.urlsafe_b64encode(json.dumps({'exp': exp}).encode()).decode().rstrip('=')
    return 'test.' + payload + '.not-a-signature'


class SmartlockSessionWarningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for attr, value in [('WORKSPACE_ROOT', self.root),
                            ('SECURE_ENV_PATH', self.root / 'secure/session.env'),
                            ('STATE_PATH', self.root / 'data/lock-state.json')]:
            p = patch.object(M, attr, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(M.os.environ, {}, clear=True)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(M, 'datetime')
        clock = p.start()
        clock.now.return_value = datetime.fromtimestamp(NOW, timezone.utc)
        self.addCleanup(p.stop)
        p = patch.object(M.requests, 'Session', side_effect=AssertionError('network forbidden'))
        p.start()
        self.addCleanup(p.stop)
        self.current = token(NOW + 30 * 86400)
        self.write_env(self.current)

    def write_env(self, bearer):
        M.SECURE_ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
        M.SECURE_ENV_PATH.write_text('HOSPITABLE_BEARER=' + bearer + '\n'
                                     'HOSPITABLE_COOKIE=accessToken=' + bearer + '\n')

    def maintenance(self, ok=True, checked_at=NOW):
        path = self.root / 'data/hospitable/session_maintenance.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'ok': ok, 'checked_at': checked_at}))

    def run_check(self):
        output = io.StringIO()
        healthy = [{'id': 'test-lock', 'name': 'Test lock',
                    'device_properties': {'online': True, 'locked': True,
                                          'battery': {'percentage': 80}}}]
        with patch('sys.argv', ['check_smartlock_health.py', '--json', '--send-whatsapp']):
            with patch.object(M, 'list_all_devices', return_value=healthy), redirect_stdout(output):
                status = M.main()
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['issues'], {'disconnected': [], 'critical_battery': []})
        self.assertFalse(result['alert_sent'])
        self.assertNotIn(self.current, output.getvalue())
        return result

    def assert_warning(self, result):
        self.assertTrue(result['session_renewal_warning'])
        self.assertTrue(result['alert_needed'])
        self.assertTrue(result['delivery_required'])
        self.assertIn('Hospitable', result['alert_message'])
        self.assertEqual(result['whatsapp_target'], M.DEFAULT_WHATSAPP_TARGET)

    def test_fresh_file_replaces_expired_gateway_bearer_and_cookie(self):
        stale = token(NOW - 1)
        with patch.dict(M.os.environ, {'HOSPITABLE_BEARER': stale,
                                       'HOSPITABLE_COOKIE': 'accessToken=' + stale}):
            bearer, cookie = M.resolve_creds()
        self.assertEqual(bearer, self.current)
        self.assertEqual(cookie, 'accessToken=' + self.current)

    def test_newer_gateway_credentials_win_over_older_file(self):
        newer = token(NOW + 40 * 86400)
        with patch.dict(M.os.environ, {'HOSPITABLE_BEARER': newer,
                                       'HOSPITABLE_COOKIE': 'accessToken=' + newer}):
            bearer, cookie = M.resolve_creds()
        self.assertEqual(bearer, newer)
        self.assertEqual(cookie, 'accessToken=' + newer)

    def test_newer_gateway_bearer_without_cookie_cannot_borrow_stale_file_cookie(self):
        newer = token(NOW + 40 * 86400)
        with patch.dict(M.os.environ, {'HOSPITABLE_BEARER': newer}):
            bearer, cookie = M.resolve_creds()
        self.assertEqual(bearer, newer)
        self.assertEqual(cookie, 'accessToken=' + newer)

    def test_failed_maintenance_warns_with_healthy_locks(self):
        self.maintenance(ok=False)
        self.assert_warning(self.run_check())

    def test_stale_maintenance_warns_with_healthy_locks(self):
        self.maintenance(checked_at=NOW - 26 * 3600 - 1)
        self.assert_warning(self.run_check())

    def test_expiry_at_and_inside_seven_day_window_warns(self):
        self.maintenance()
        for remaining in [7 * 86400, 7 * 86400 - 1, 3600]:
            with self.subTest(remaining=remaining):
                self.write_env(token(NOW + remaining))
                self.assert_warning(self.run_check())

    def test_missing_maintenance_state_warns_with_healthy_locks(self):
        self.assert_warning(self.run_check())

    def test_invalid_maintenance_json_warns_with_healthy_locks(self):
        self.maintenance()
        (self.root / 'data/hospitable/session_maintenance.json').write_text('{invalid')
        self.assert_warning(self.run_check())

    def test_nonobject_maintenance_state_warns_with_healthy_locks(self):
        self.maintenance()
        for value in [[], None]:
            with self.subTest(value=value):
                (self.root / 'data/hospitable/session_maintenance.json').write_text(json.dumps(value))
                self.assert_warning(self.run_check())

    def test_healthy_maintenance_and_locks_need_no_alert(self):
        self.maintenance()
        result = self.run_check()
        self.assertIsNone(result['session_renewal_warning'])
        self.assertIsNone(result['alert_message'])
        self.assertFalse(result['alert_needed'])
        self.assertFalse(result['delivery_required'])

    def test_expiry_just_outside_window_does_not_warn(self):
        self.maintenance()
        self.write_env(token(NOW + 7 * 86400 + 1))
        result = self.run_check()
        self.assertFalse(result['alert_needed'])
        self.assertFalse(result['delivery_required'])



class AuthErrorTests(unittest.TestCase):
    def test_auth_error_keeps_the_detail_the_dashboard_reads(self):
        self.assertEqual(M.SmartlockAuthError('expired').detail, {})
        self.assertEqual(M.SmartlockAuthError('expired', detail={'a': 1}).detail, {'a': 1})


    def test_unreadable_saved_expiry_does_not_hide_a_valid_token(self):
        ages = {'good': {'exp': 9e12}, 'bad': {'exp': None}}
        with tempfile.TemporaryDirectory() as folder, patch.object(M, 'SECURE_ENV_PATH', Path(folder) / 'e'), \
             patch.object(M, 'jwt_claims', side_effect=lambda t: ages.get(t, {})), \
             patch.dict(M.os.environ, {'HOSPITABLE_BEARER': 'good', 'HOSPITABLE_COOKIE': ''}):
            M.SECURE_ENV_PATH.write_text('HOSPITABLE_BEARER=bad\n')
            self.assertEqual(M.resolve_creds()[0], 'good')


if __name__ == '__main__':
    unittest.main()
