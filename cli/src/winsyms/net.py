"""HTTP GET with retries, shared by everything that reads published data."""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

# Some commands make hundreds of requests; one blip must not end such a run
RETRY = Retry(total=4, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))


def fetch(url, headers=None):
    try:
        with requests.Session() as session:
            session.mount("https://", HTTPAdapter(max_retries=RETRY))
            resp = session.get(url, headers=headers, timeout=120)
            resp.raise_for_status()
            return resp
    except requests.RequestException as e:
        raise SystemExit(f"error: failed to download {url}: {e}") from e
