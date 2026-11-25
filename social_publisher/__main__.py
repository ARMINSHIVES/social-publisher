"""python -m social_publisher <command>

  serve                          run the MCP server on stdio (what Claude Code or an MCP hub starts)
  worker                         run the scheduler worker (fires scheduled posts, pulls stats)
  auth youtube|instagram|tiktok  first sign-in in the browser; tokens go to Credential Manager
  auth instagram --paste         store a long-lived token generated in the Meta App Dashboard instead
  secret set NAME                store an app credential (prompts, no echo)
  secret check                   which credentials and tokens are present (never prints them)
  approve POST_ID                approve a queued post from this terminal
  resolve POST_ID posted [ID]    after a needs_check: it did go out (optional platform id)
  resolve POST_ID not-posted     after a needs_check: it didn't; the post can be published again
  list                           posts and their states
"""
import getpass
import sys

from . import config, db, gate, oauth, vault

SECRETS = ("GOOGLE_CLIENT_SECRETS", "IG_APP_ID", "IG_APP_SECRET", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET",
           "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")


def main(argv: list[str]) -> int:
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "serve":
        from .server import mcp
        mcp.run(show_banner=False)
    elif cmd == "worker":
        from .worker import main as run_worker
        run_worker()
    elif cmd == "auth" and rest and rest[0] in config.PLATFORMS:
        if rest[0] == "instagram" and "--paste" in rest:
            print(oauth.login_instagram(pasted_token=getpass.getpass("Long-lived Instagram token: ").strip()))
        else:
            print({"youtube": oauth.login_youtube, "instagram": oauth.login_instagram,
                   "tiktok": oauth.login_tiktok}[rest[0]]())
    elif cmd == "secret" and rest[:1] == ["set"] and len(rest) == 2:
        if rest[1] == "GOOGLE_CLIENT_SECRETS":
            path = input("Path to the downloaded client_secret_*.json: ").strip().strip('"')
            with open(path, encoding="utf-8") as f:
                vault.set_secret(rest[1], f.read())
        else:
            vault.set_secret(rest[1], getpass.getpass(f"{rest[1]}: "))
        print(f"stored {rest[1]}")
    elif cmd == "secret" and rest[:1] == ["check"]:
        for n in SECRETS:
            print(f"{n:24} {'present' if vault.secret(n) else 'missing'}")
        for p in config.PLATFORMS:
            print(f"{p + ' token':24} {'present' if vault.get_token(p) else 'missing'}")
    elif cmd == "approve" and len(rest) == 1:
        post = db.get_post(rest[0])
        if not post:
            print(f"no post {rest[0]}")
            return 1
        print(gate.summary(post, (vault.get_token(post["platform"]) or {}).get("account")))
        if input("Type yes to approve: ").strip().lower() != "yes":
            print("not approved")
            return 1
        print(gate.public(gate.approve(post, by="owner via terminal"))["status"])
    elif cmd == "resolve" and len(rest) >= 2 and rest[1] in ("posted", "not-posted"):
        post = db.get_post(rest[0])
        if not post or post["status"] != "needs_check":
            print("only a needs_check post can be resolved")
            return 1
        if rest[1] == "posted":
            db.update_post(post["id"], status="published", platform_id=rest[2] if len(rest) > 2 else None,
                           live_at=post["attempt_started_at"])
        else:
            db.update_post(post["id"], status="failed", container_id=None)
        db.audit("resolved", post["id"], outcome=rest[1])
        print(db.get_post(post["id"])["status"])
    elif cmd == "list":
        for p in db.posts():
            print(f"{p['id']}  {p['platform']:9} {p['status']:16} {p['schedule_at'] or '':25} {p['title'][:40]}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
