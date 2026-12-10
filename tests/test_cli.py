import json

import cli


def run(argv, capsys):
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


def test_bad_args_return_json(capsys):
    code, out = run(["scrape", "--bogus", "https://x.test"], capsys)
    assert code == 1 and out["success"] is False and "unrecognized" in out["error"]


def test_missing_url_returns_json(capsys):
    code, out = run(["crawl"], capsys)
    assert code == 1 and out["success"] is False


def test_shortcut_with_flag_before_url(monkeypatch, capsys):
    seen = {}

    async def fake_run(args):
        seen["cmd"], seen["js"], seen["url"] = args.command, args.js, args.url
        return {"success": True}

    monkeypatch.setattr(cli, "run", fake_run)
    code, _ = run(["--js", "https://x.test"], capsys)
    assert code == 0 and seen == {"cmd": "scrape", "js": True, "url": "https://x.test"}
    run(["ejemplo.com"], capsys)
    assert seen["cmd"] == "scrape" and seen["url"] == "ejemplo.com"
