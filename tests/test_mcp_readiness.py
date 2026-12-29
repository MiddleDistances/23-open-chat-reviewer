import unittest
from unittest.mock import patch

from chatreview import mcp_readiness as readiness


class Checks(unittest.TestCase):
    @patch("chatreview.mcp_readiness.time.sleep")
    @patch("chatreview.mcp_readiness.probe", side_effect=[ConnectionRefusedError(), False, True])
    def test_delayed(self, probe, sleep):
        self.assertTrue(readiness.wait("mcp", 3))
        self.assertEqual(sleep.call_count, 2)

    @patch("chatreview.mcp_readiness.time.sleep")
    @patch("chatreview.mcp_readiness.probe", return_value=False)
    def test_stuck(self, probe, sleep):
        self.assertFalse(readiness.wait("tunnel", 3))
        self.assertEqual(probe.call_count, 3)

    def test_wrong_server(self):
        self.assertFalse(readiness.initialized(b'{"id":1,"error":{}}'))
        self.assertFalse(readiness.initialized(b'{"id":1,"result":{"serverInfo":{"name":"other"}}}'))


def test_readiness_requires_http_success_and_ready_body():
    with patch.object(readiness.http.client, "HTTPConnection") as factory:
        conn = factory.return_value
        response = conn.getresponse.return_value
        response.status = 503
        response.read.return_value = b"ready"
        assert not readiness.probe("tunnel")
        response.status = 200
        response.read.return_value = b"starting"
        assert not readiness.probe("tunnel")
        response.read.return_value = b"ready\n"
        assert readiness.probe("tunnel")
        assert conn.close.call_count == 3


def test_poll_age():
    from chatreview.tunnel_watch import poll_age

    assert poll_age('# HELP x\ncommands_poll_last_successful_timestamp_seconds{x="a"} 1.2e3', 1500) == 300


def test_watch_respects_manual_stop_and_transient_failure():
    from chatreview import tunnel_watch as watch

    with (
        patch.object(watch, "eligible", side_effect=[False, True, True, True, True]),
        patch.object(watch, "stalled", side_effect=[True, False, True, True]),
        patch.object(watch.time, "sleep"),
        patch.object(watch.subprocess, "run") as restart,
    ):
        watch.check()
        watch.check()
        restart.assert_not_called()
        watch.check()
        restart.assert_called_once_with(
            ["systemctl", "--user", "try-restart", "--no-block", watch.UNIT], check=True
        )
