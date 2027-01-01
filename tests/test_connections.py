import json
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

for mod in ["httpx"]:
    try:
        __import__(mod)
    except (ImportError, AttributeError):
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

from app.connections import (
    disconnect_source,
    extract_oauth_code,
    finish_lidl_oauth,
    get_connections_status,
    normalize_nextcloud_webdav_url,
    save_browser_session,
    select_revolut_account,
    start_lidl_oauth,
    test_connection,
)


def test_connections_status_and_browser_session():
    print("Testing connections status, browser session upload, and disconnect...")
    with tempfile.TemporaryDirectory() as root:
        sdir = os.path.join(root, "sessions")
        qdir = os.path.join(root, "queue")
        os.makedirs(os.path.join(qdir, "dm"))
        with open(os.path.join(qdir, "dm", "receipt.pdf"), "wb") as f:
            f.write(b"%PDF-1.4")

        cards = get_connections_status(sdir, qdir)
        ids = [c["id"] for c in cards]
        assert ids == ["lidl", "dm", "action", "obi", "revolut", "joe"], f"Got {ids}"

        dm_card = next(c for c in cards if c["id"] == "dm")
        assert dm_card["connected"] is False
        assert dm_card["queued_count"] == 1

        # Reject invalid session JSON
        try:
            save_browser_session(sdir, "dm", b'{"foo": "bar"}')
            assert False, "Expected ValueError for invalid Playwright session"
        except ValueError:
            pass

        # Save valid Playwright session JSON + simulated persistent browser profile dir
        save_browser_session(sdir, "dm", json.dumps({"cookies": [{"name": "sid"}], "origins": []}).encode("utf-8"))
        prof_dir = os.path.join(sdir, "browser_profiles", "dm")
        os.makedirs(prof_dir, exist_ok=True)
        with open(os.path.join(prof_dir, ".seed_stamp"), "w") as f:
            f.write("abc")
        cards_after = get_connections_status(sdir, qdir)
        assert next(c for c in cards_after if c["id"] == "dm")["connected"] is True

        # Disconnect removes both state JSON and persistent Chromium profile
        assert disconnect_source(sdir, "dm") is True
        assert not os.path.exists(prof_dir)
        cards_disc = get_connections_status(sdir, qdir)
        assert next(c for c in cards_disc if c["id"] == "dm")["connected"] is False

    print("Connections status & browser session tests passed!")


def test_lidl_oauth_flow_and_revolut_select():
    print("Testing Lidl PKCE OAuth start/finish and Revolut account selection...")
    with tempfile.TemporaryDirectory() as root:
        sdir = os.path.join(root, "sessions")
        qdir = os.path.join(root, "queue")

        auth_url = start_lidl_oauth(sdir)
        assert "accounts.lidl.com/connect/authorize" in auth_url
        assert "code_challenge=" in auth_url

        assert extract_oauth_code("com.lidlplus.app://callback?code=ABC123&scope=openid") == "ABC123"
        assert extract_oauth_code("RAW_CODE") == "RAW_CODE"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"refresh_token": "lidl-refresh-xyz"}
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.return_value = mock_resp

        with patch("app.connections.httpx.Client", return_value=mock_client):
            saved = finish_lidl_oauth(sdir, "com.lidlplus.app://callback?code=ABC123")
            assert saved["refresh_token"] == "lidl-refresh-xyz"

        # Revolut account selection
        select_revolut_account(
            sdir,
            account_uid="uid-eur-1",
            account_name="Revolut",
            app_id="11111111-1111-1111-1111-111111111111",
            valid_until="2027-03-30T00:00:00Z",
        )
        cards = get_connections_status(sdir, qdir)
        assert next(c for c in cards if c["id"] == "lidl")["connected"] is True
        rev_card = next(c for c in cards if c["id"] == "revolut")
        assert rev_card["connected"] is True
        assert "2027-03-30" in rev_card["detail"]

    print("Lidl OAuth and Revolut selection tests passed!")


def test_live_connection_check_and_health_badges():
    print("Testing test_connection live checks and persisted health badges...")
    with tempfile.TemporaryDirectory() as root:
        sdir = os.path.join(root, "sessions")
        qdir = os.path.join(root, "queue")

        # Save Action + dm sessions
        save_browser_session(sdir, "action", json.dumps({"cookies": [{"name": "sid", "value": "x", "domain": ".action.com"}]}).encode())
        save_browser_session(sdir, "dm", json.dumps({"cookies": [{"name": "sid", "value": "x", "domain": ".dm.at"}]}).encode())

        # Action returns USER_LOGGED_OUT -> marked expired
        mock_action_resp = MagicMock()
        mock_action_resp.status_code = 200
        mock_action_resp.json.return_value = {
            "errors": [{"message": "Invalid access or refresh token", "extensions": {"code": "USER_LOGGED_OUT"}}],
            "data": None,
        }
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.post.return_value = mock_action_resp

        with patch("app.connections.httpx.Client", return_value=mock_client):
            res = test_connection(sdir, qdir, "action")
            assert res["state"] == "expired", f"Got {res}"

        # dm returns 200 -> marked ok
        mock_dm_resp = MagicMock()
        mock_dm_resp.status_code = 200
        mock_client.get.return_value = mock_dm_resp
        with patch("app.connections.httpx.Client", return_value=mock_client):
            res_dm = test_connection(sdir, qdir, "dm")
            assert res_dm["state"] == "ok", f"Got {res_dm}"

        cards = {c["id"]: c for c in get_connections_status(sdir, qdir)}
        assert cards["action"]["health_state"] == "expired"
        assert cards["dm"]["health_state"] == "ok"

        # Re-saving Action session clears expired health badge
        save_browser_session(sdir, "action", json.dumps({"cookies": [{"name": "sid", "value": "new", "domain": ".action.com"}]}).encode())
        cards2 = {c["id"]: c for c in get_connections_status(sdir, qdir)}
        assert cards2["action"]["health_state"] == ""

        # Browser Nextcloud Files URL auto-converts to WebDAV endpoint
        converted = normalize_nextcloud_webdav_url(
            "https://nextcloud.mgugleta.com/index.php/apps/files/files/119832?dir=/Photos/Receipts/joe%20app",
            "gugl",
        )
        assert converted == "https://nextcloud.mgugleta.com/remote.php/dav/files/gugl/Photos/Receipts/joe%20app", converted

    print("Live connection check & health badge tests passed!")


if __name__ == "__main__":
    test_connections_status_and_browser_session()
    test_lidl_oauth_flow_and_revolut_select()
    test_live_connection_check_and_health_badges()
    print("\nAll connections tests passed successfully!")
