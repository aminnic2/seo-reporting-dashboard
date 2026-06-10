"""SEO dashboard backend package."""
import os
from pathlib import Path


def _load_dotenv() -> None:
    """Load a .env file into the environment (CWD first, then the repo root) without
    overriding variables that are already set. This makes keys like PAGESPEED_API_KEY
    'just work' locally when placed in a .env file. In Docker, real env vars are already
    set (e.g. by docker-compose), so this is a harmless no-op there.
    """
    candidates = [Path.cwd() / ".env", Path(__file__).resolve().parent.parent / ".env"]
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen or not path.is_file():
            seen.add(key)
            continue
        seen.add(key)
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                name = name.strip()
                value = value.strip().strip('"').strip("'")
                if name and name not in os.environ:
                    os.environ[name] = value
        except Exception:
            pass


_load_dotenv()
