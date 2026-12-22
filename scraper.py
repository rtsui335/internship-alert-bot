import argparse
import hashlib
import math
import json
import os
import re
from pathlib import Path
from time import sleep
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup


SOURCE_URL = (
    "https://raw.githubusercontent.com/"
    "SimplifyJobs/Summer2027-Internships/dev/README.md"
)

SEEN_FILE = Path("seen_jobs.json")
MAX_ALERTS = 5
MAX_BACKLOG = 50
MAX_RETRY_SECONDS = 30

# Roles for now are SWE and Data Science related. This can be expanded later

ROLE_CATEGORIES = {
    "Software Engineering": [
        "software engineer",
        "software engineering",
        "software developer",
        "swe intern",
        "full stack",
        "fullstack",
        "backend",
        "back end",
        "frontend",
        "front end",
        "web developer",
        "mobile engineer",
        "ios engineer",
        "android engineer",
    ],

    "AI / Machine Learning": [
        "machine learning",
        "ml engineer",
        "artificial intelligence",
        "ai engineer",
        "computer vision",
        "deep learning",
        "nlp",
        "natural language processing",
    ],

    "Data": [
        "data engineer",
        "data scientist",
        "data science",
        "analytics engineer",
        "data platform",
    ],

    "Cloud / Infrastructure": [
        "cloud engineer",
        "platform engineer",
        "devops",
        "site reliability",
        "sre",
        "infrastructure engineer",
        "infrastructure software",
    ],

    "Cybersecurity": [
        "security engineer",
        "cybersecurity",
        "cyber security",
        "application security",
        "information security",
        "security analyst",
        "product security",
    ],

    "Systems / Firmware": [
        "firmware engineer",
        "firmware",
        "embedded software",
        "embedded systems",
        "systems software",
        "system software",
        "kernel",
        "operating systems",
    ],
}

def get_readme():
    response = requests.get(SOURCE_URL, timeout=30)
    response.raise_for_status()
    return response.text


def clean_markdown(text):
    # Convert markdown links: [Google](url) -> Google
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    # Remove basic HTML
    text = re.sub(r"<[^>]+>", "", text)

    return text.strip()


def extract_link(text):
    match = re.search(r'href="([^"]+)"', text)

    if match:
        return match.group(1)

    match = re.search(r"\]\((https?://[^)]+)\)", text)

    if match:
        return match.group(1)

    return None


def parse_jobs(readme):
    jobs = []
    current_company = None

    soup = BeautifulSoup(readme, "html.parser")

    for row in soup.find_all("tr"):
        columns = row.find_all("td")

        # Expected:
        # Company | Role | Location | Application | Age
        if len(columns) < 4:
            continue

        company = columns[0].get_text(" ", strip=True)
        role = columns[1].get_text(" ", strip=True)
        location = columns[2].get_text(", ", strip=True)

        # Simplify uses a continuation marker for another position
        # at the same company.
        if company == "\u21b3":
            if current_company is None:
                # A continuation row without a preceding company is malformed.
                continue
            company = current_company
        else:
            current_company = company

        application_links = columns[3].find_all("a", href=True)

        if not application_links:
            continue

        # First link is normally the direct employer application.
        link = application_links[0]["href"]
        if not link.startswith("https://") or not company or not role:
            continue

        jobs.append({
            "company": company,
            "role": role,
            "location": location,
            "link": link,
            "source": "Simplify",
        })

    return jobs


def get_category(job):
    role = job["role"].lower()

    for category, keywords in ROLE_CATEGORIES.items():
        if any(keyword in role for keyword in keywords):
            return category

    return None


def is_relevant(job):
    return get_category(job) is not None


def job_id(job):
    url = urlsplit(job["link"])
    # Ignore marketing tags without discarding parameters that identify jobs.
    query = [
        (key, value)
        for key, value in parse_qsl(url.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and not (key == "ref" and value.casefold() == "simplify")
    ]
    stable_url = urlunsplit(url._replace(query=urlencode(query)))
    return hashlib.sha256(stable_url.encode("utf-8")).hexdigest()

def load_seen():
    if not SEEN_FILE.exists():
        return set()

    try:
        with SEEN_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not read {SEEN_FILE}: {error}") from error

    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise RuntimeError(f"{SEEN_FILE} must contain a JSON list of job IDs.")

    return set(data)


def save_seen(seen):
    temporary_file = SEEN_FILE.with_suffix(".tmp")
    with temporary_file.open("w", encoding="utf-8") as file:
        json.dump(sorted(seen), file, indent=2)
        file.write("\n")
    temporary_file.replace(SEEN_FILE)


def send_discord(job, webhook_url):
    category = get_category(job) or "Other"

    payload = {
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": "Alert: New Summer 2027 Internship",
                "description": f"{category}\n\n**{job['role']}**",
                "url": job["link"],
                "fields": [
                    {
                        "name": "Company",
                        "value": job["company"],
                        "inline": True,
                    },
                    {
                        "name": "Location",
                        "value": job["location"] or "Not listed",
                        "inline": True,
                    },
                    {
                        "name": "Application",
                        "value": f"[Apply Here]({job['link']})",
                        "inline": False,
                    },
                ],
                "footer": {
                    "text": "SimplifyJobs Summer 2027 Internship Monitor"
                },
            }
        ]
    }

    for attempt in range(3):
        try:
            response = requests.post(
                webhook_url, params={"wait": "true"}, json=payload,
                timeout=30, allow_redirects=False,
            )
        except requests.RequestException:
            # An ambiguous delivery should not be retried in this run,
            # and request exceptions can contain the secret webhook URL.
            raise RuntimeError("Discord delivery could not be confirmed.") from None
        if response.status_code == 200:
            try:
                receipt = response.json()
            except ValueError:
                raise RuntimeError("Discord returned no valid message receipt.") from None
            if not isinstance(receipt, dict) or not receipt.get("id"):
                raise RuntimeError("Discord returned no message ID.")
            return
        if response.status_code != 429:
            raise RuntimeError(f"Discord returned HTTP {response.status_code}.")
        if attempt == 2:
            break
        try:
            delay = float(response.headers["Retry-After"])
        except (KeyError, ValueError, TypeError):
            raise RuntimeError("Discord rate limited delivery without a usable Retry-After.") from None
        if not math.isfinite(delay) or not 0 <= delay <= MAX_RETRY_SECONDS:
            raise RuntimeError("Discord retry delay is outside this run's limit.")
        sleep(max(delay, 0.25))
    raise RuntimeError("Discord is still rate limiting delivery; remaining jobs stay pending.")


def main(mode="dry-run", source_file=None):
    print("Checking SimplifyJobs...")
    readme = Path(source_file).read_text(encoding="utf-8") if source_file else get_readme()
    jobs = parse_jobs(readme)
    relevant = {}
    for job in jobs:
        if is_relevant(job):
            relevant.setdefault(job_id(job), job)
    if not relevant:
        raise RuntimeError("No matching jobs parsed; refusing to send or update state.")
    seen = load_seen()
    pending = [(key, job) for key, job in relevant.items() if key not in seen]
    print(f"{len(jobs)} parsed; {len(relevant)} unique matches; {len(pending)} pending.")

    if mode == "dry-run":
        for _, job in pending[:MAX_ALERTS]:
            print(f"Preview: {job['company']} | {job['role']}")
        print("Dry run: no Discord messages or state changes.")
        return
    if mode == "baseline":
        save_seen(seen | set(relevant))
        print(f"Added {len(pending)} existing listings to baseline; no Discord messages.")
        return
    if not seen or len(pending) > MAX_BACKLOG:
        raise RuntimeError("Missing baseline or unusual backlog. Preview before restoring delivery.")
    if not pending:
        return
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        raise RuntimeError("DISCORD_WEBHOOK_URL is not set.")
    for key, job in pending[:MAX_ALERTS]:
        send_discord(job, webhook_url)
        seen.add(key)
        save_seen(seen)
        print(f"Sent: {job['company']} | {job['role']}")
    print(f"{max(0, len(pending) - MAX_ALERTS)} remaining for a later run.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--notify", action="store_true", help="Send up to five new alerts")
    mode.add_argument("--baseline", action="store_true", help="Record existing listings without sending")
    parser.add_argument("--source-file", help="Use a local README snapshot (never for live delivery)")
    args = parser.parse_args()
    if args.source_file and args.notify:
        parser.error("--source-file cannot be used with --notify")
    main("notify" if args.notify else "baseline" if args.baseline else "dry-run", args.source_file)
