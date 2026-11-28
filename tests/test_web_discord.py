"""The Settings page: the Discord webhook is a secret, and the test button reports what Discord said."""

from disc_ripper import db, notify, settings

from .test_web_pages import VALID

URL = "https://discord.com/api/webhooks/1/SECRET-TOKEN"


def fake_send(client, result):
    calls = []

    def send(url, content, mention):
        calls.append((url, content, mention))
        return result

    client.app.state.services.discord_send = send
    return calls


def test_settings_page_has_the_discord_group_and_test_button(logged_in_client):
    html = logged_in_client.get("/settings").text
    assert "<h2>Discord</h2>" in html and html.index("<h2>Jellyfin</h2>") < html.index("<h2>Discord</h2>")
    assert 'hx-post="/settings/discord-test"' in html
    assert 'name="discord_webhook_url"' in html and 'type="password"' in html.split('name="discord_webhook_url"')[0][-80:]


def test_webhook_is_never_rendered_back(logged_in_client, config):
    data = {**VALID, "discord_webhook_url": URL}
    assert logged_in_client.post("/settings", data=data).status_code == 200
    assert "SECRET-TOKEN" not in logged_in_client.get("/settings").text
    conn = db.connect(config.db_path)
    assert settings.get(conn, "discord_webhook_url") == URL
    conn.close()
    bad = logged_in_client.post("/settings", data={**VALID, "discord_webhook_url": "https://evil.example/x", "work_budget_gb": "x"})
    assert bad.status_code == 400 and "evil.example" not in bad.text


def test_blank_webhook_keeps_the_stored_one(logged_in_client, config):
    logged_in_client.post("/settings", data={**VALID, "discord_webhook_url": URL})
    logged_in_client.post("/settings", data={**VALID, "discord_webhook_url": ""})
    conn = db.connect(config.db_path)
    assert settings.get(conn, "discord_webhook_url") == URL
    conn.close()


def test_test_message_sent(logged_in_client):
    calls = fake_send(logged_in_client, notify.Sent(204))
    r = logged_in_client.post("/settings/discord-test", data={**VALID, "discord_webhook_url": URL})
    assert r.status_code == 200 and "Sent." in r.text and 'id="discord-test-result"' in r.text
    assert calls[0][0] == URL and calls[0][2] is None
    assert "SECRET-TOKEN" not in r.text


def test_test_message_uses_the_stored_url_when_the_field_is_blank(logged_in_client):
    logged_in_client.post("/settings", data={**VALID, "discord_webhook_url": URL})
    calls = fake_send(logged_in_client, notify.Sent(204))
    r = logged_in_client.post("/settings/discord-test", data={**VALID, "discord_webhook_url": ""})
    assert "Sent." in r.text and calls[0][0] == URL


def test_test_message_reports_discord_status_and_unreachable(logged_in_client):
    fake_send(logged_in_client, notify.Sent(404))
    r = logged_in_client.post("/settings/discord-test", data={**VALID, "discord_webhook_url": URL})
    assert "Discord said: 404" in r.text
    fake_send(logged_in_client, notify.Sent(0))
    r = logged_in_client.post("/settings/discord-test", data={**VALID, "discord_webhook_url": URL})
    assert "Couldn&#x27;t reach Discord." in r.text or "Couldn't reach Discord." in r.text


def test_test_message_without_any_url_or_a_wrong_one(logged_in_client):
    calls = fake_send(logged_in_client, notify.Sent(204))
    assert "Enter the webhook address" in logged_in_client.post("/settings/discord-test", data={}).text
    r = logged_in_client.post("/settings/discord-test", data={"discord_webhook_url": "http://127.0.0.1/x"})
    assert "not a Discord webhook" in r.text and calls == []
