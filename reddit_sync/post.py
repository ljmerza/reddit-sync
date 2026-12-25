"""Submit one post, written in a markdown file, to several subreddits."""

import getpass
import random
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import click
import requests

from reddit_sync.io_utils import confirm
from reddit_sync.reddit.session import BASE_URL, RedditSession

MIN_WAIT = 30
MAX_WAIT = 60
MAX_TITLE = 300
MAX_BODY = 40_000
TIMEOUT = 30


@dataclass
class Post:
    """What gets submitted. A post with a url is a link post, otherwise a text post."""

    title: str
    body: str = ""
    url: str = ""


class SubmitError(Exception):
    """Reddit refused the post. should_stop means the next subreddit would fail too."""

    def __init__(self, message: str, should_stop: bool = False):
        super().__init__(message)
        self.should_stop = should_stop


def parse_post(text: str) -> Post:
    """Read a post from markdown.

    The title comes from front matter (`title:`, and `url:` for a link post), or from a
    first line that is a `# Heading`. Everything after it is the body.
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n").strip()
    fields: dict[str, str] = {}

    front_matter = re.match(r"---\n(.*?)\n---(?:\n|$)", text, re.DOTALL)
    heading = re.match(r"#\s+(.+)(?:\n|$)", text)
    if front_matter:
        for line in front_matter.group(1).splitlines():
            if not line.strip():
                continue
            key, separator, value = line.partition(":")
            key = key.strip().lower()
            if not separator or key not in ("title", "url"):
                raise ValueError(f"unknown line in the front matter: {line!r} (use title: and url:)")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            fields[key] = value
        body = text[front_matter.end() :].strip()
    elif heading:
        fields["title"] = heading.group(1).strip()
        body = text[heading.end() :].strip()
    else:
        raise ValueError("no title: start the file with '# Title' or a front matter block")

    post = Post(title=fields.get("title", ""), body=body, url=fields.get("url", ""))
    if not post.title:
        raise ValueError("the title is empty")
    if len(post.title) > MAX_TITLE:
        raise ValueError(f"the title is {len(post.title)} characters, Reddit allows {MAX_TITLE}")
    if post.url and post.body:
        raise ValueError("a link post can't have a body: remove the url or the text")
    if len(post.body) > MAX_BODY:
        raise ValueError(f"the body is {len(post.body)} characters, Reddit allows {MAX_BODY}")
    return post


def parse_subreddits(text: str) -> list[str]:
    """Split a comma-separated list, accepting r/name, /r/name and duplicates."""
    subreddits: dict[str, str] = {}
    for part in text.split(","):
        name = re.sub(r"^/?r/", "", part.strip(), flags=re.IGNORECASE).rstrip("/")
        if not name:
            continue
        if not re.fullmatch(r"\w{2,24}", name, re.ASCII):
            raise ValueError(f"not a subreddit name: {part.strip()!r}")
        subreddits.setdefault(name.lower(), name)
    if not subreddits:
        raise ValueError("no subreddits given")
    return list(subreddits.values())


def get_username(session: RedditSession) -> str:
    """Name of the logged-in account, or an empty string."""
    try:
        resp = session.http.get(f"{BASE_URL}/api/me.json", timeout=TIMEOUT)
        return resp.json().get("data", {}).get("name", "")
    except (requests.RequestException, ValueError, AttributeError):
        return ""


def submit(session: RedditSession, subreddit: str, post: Post) -> str:
    """Submit the post to one subreddit and return its URL."""
    data = {
        "api_type": "json",
        "sr": subreddit,
        "title": post.title,
        "kind": "link" if post.url else "self",
        "resubmit": "true",
        "sendreplies": "true",
        "uh": session.modhash,
    }
    if post.url:
        data["url"] = post.url
    else:
        data["text"] = post.body

    try:
        resp = session.http.post(f"{BASE_URL}/api/submit", data=data, timeout=TIMEOUT)
    except requests.RequestException as error:
        # The request may have arrived, so a retry could post it twice.
        raise SubmitError(f"no answer ({type(error).__name__}), check the subreddit before retrying", True) from error

    if resp.status_code == 429:
        raise SubmitError("Reddit is rate limiting you", True)
    try:
        result = resp.json()["json"]
    except (ValueError, KeyError, TypeError):
        raise SubmitError(f"unexpected answer (status {resp.status_code})", resp.status_code != 404) from None

    errors = result.get("errors") or []
    if errors:
        codes = {str(error[0]) for error in errors}
        message = "; ".join(f"{error[0]}: {error[1]}" for error in errors)
        raise SubmitError(message, bool(codes & {"RATELIMIT", "USER_REQUIRED", "BAD_CAPTCHA"}))
    return result.get("data", {}).get("url", "") or "posted, but Reddit gave no link"


def post_to_all(session: RedditSession, post: Post, subreddits: list[str]) -> bool:
    """Submit to each subreddit with a random wait in between. True when all worked."""
    failed: list[str] = []
    remaining = list(subreddits)
    try:
        while remaining:
            subreddit = remaining[0]
            print(f"[{len(subreddits) - len(remaining) + 1}/{len(subreddits)}] r/{subreddit} ... ", end="", flush=True)
            try:
                print(submit(session, subreddit, post))
                remaining.pop(0)
            except SubmitError as error:
                print(f"FAILED: {error}")
                if error.should_stop:
                    break
                failed.append(remaining.pop(0))
            if remaining:
                wait = random.uniform(MIN_WAIT, MAX_WAIT)
                print(f"    waiting {wait:.0f}s")
                time.sleep(wait)
    except KeyboardInterrupt:
        print("\nStopped.")

    print(f"\nPosted to {len(subreddits) - len(failed) - len(remaining)} of {len(subreddits)}.")
    if failed:
        print(f"Failed: {','.join(failed)}")
    if remaining:
        print(f"Not posted: {','.join(remaining)}")
    return not failed and not remaining


@click.command()
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-s", "--subreddits", help="Comma-separated subreddits (asked for if left out)")
@click.option("--dry-run", is_flag=True, help="Show what would be posted, without logging in")
def main(file: Path, subreddits: str | None, dry_run: bool) -> None:
    """Post a markdown FILE to several subreddits, 30 to 60 seconds apart.

    \b
    A text post:            A link post:
      # My title              ---
                              title: My title
      The body, in            url: https://example.com
      markdown.               ---
    """
    try:
        post = parse_post(file.read_text(encoding="utf-8"))
        names = parse_subreddits(subreddits or input("Subreddits (comma-separated): "))
    except ValueError as error:
        raise click.ClickException(str(error)) from None

    print(f"\nTitle: {post.title}")
    print(f"Link:  {post.url}" if post.url else f"Text:  {len(post.body)} characters")
    print(f"To:    {', '.join(f'r/{name}' for name in names)}\n")
    if dry_run:
        print("Dry run, nothing posted.")
        return

    session = RedditSession(getpass.getpass("Paste reddit_session cookie: ").strip())
    username = get_username(session)
    if not username:
        raise click.ClickException("not logged in: the cookie is wrong or has expired")
    if not session.modhash:
        raise click.ClickException("Reddit gave no modhash token, so posting would fail")

    if not confirm(f"Post this as u/{username} to {len(names)} subreddit(s)?"):
        print("Nothing posted.")
        return
    if not post_to_all(session, post, names):
        sys.exit(1)


if __name__ == "__main__":
    main()
