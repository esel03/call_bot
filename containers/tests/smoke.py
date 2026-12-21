"""Agrobot loopback HTTP smoke test. Use --create only on a fresh disposable DB.

Default and --persist use GET only. Restart the test container with the same
volume between --create and --persist. No requests to the dialer or providers.
"""
import argparse
import http.client
import json
import re
import sys
import uuid

HOST, PORT = "127.0.0.1", 18787
MANAGER = "Проверка контейнера"
CAMPAIGN = "Тест сохранения Агро"
# Fictional numbers from the upstream test suite (tests/test_web_queue.py).
CONTACTS = {"+12025550103": "Цех", "+12025550104": "Бригада"}


class CheckError(Exception):
    pass


def require(condition, label):
    if not condition:
        raise CheckError(label)


def request(path, data=None, csrf=None, *, content_type="application/json"):
    # Direct connection, no environment proxy, redirection or cookie storage.
    connection = http.client.HTTPConnection(HOST, PORT, timeout=5)
    headers = {"Accept": content_type}
    body = None
    if data is not None:
        require(csrf, "missing CSRF token")
        headers.update({"Origin": f"http://{HOST}:{PORT}",
                        "X-CSRF-Token": csrf, "Content-Type": "application/json"})
        body = json.dumps(data).encode("utf-8")
    try:
        connection.request("GET" if body is None else "POST", path, body, headers)
        response = connection.getresponse()
        label = re.sub(r"[a-f0-9]{32}", "<id>", path)
        require(response.status == 200, f"{label} HTTP {response.status}")
        raw = response.read(8 * 1024 * 1024 + 1)
        require(0 < len(raw) <= 8 * 1024 * 1024, f"{label} size")
        mime = response.getheader("Content-Type", "").split(";")[0]
        if content_type == "application/javascript":
            require(mime in ("application/javascript", "text/javascript"), "JS type")
        else:
            require(mime == content_type, f"{label} type")
        return json.loads(raw) if content_type == "application/json" else raw.decode()
    finally:
        connection.close()


def tree():
    result = request("/api/tree")
    require(isinstance(result["managers"], list) and isinstance(result["studio"], dict)
            and isinstance(result["csrf"], str) and result["csrf"], "tree schema")
    return result


def readiness():
    html = request("/", content_type="text/html")
    require("Agrobot" in html and 'id="workspace"' in html, "HTML shell")
    for asset in ("app.js", "style.css"):
        path = "/static/" + asset
        require(path in html, "missing asset reference")
        mime = "text/css" if asset.endswith(".css") else "application/javascript"
        content = request(path, content_type=mime)
        if asset == "app.js":
            require(all(label in content for label in (
                "Менеджеры и кампании", "Телефония и очередь",
                "Воронка и отказы", "Журнал звонков")), "four UI sections")
    return tree()


def identifier(item):
    require(re.fullmatch(r"[a-f0-9]{32}", item["id"]), "unexpected ID")
    return item["id"]


def create(state):
    require(state["managers"] == [], "refusing to write to nonempty workspace")
    require(all(state["studio"].get(k) is False for k in (
        "public_demo", "operations", "dial", "browser_phone", "training", "stock"
    )), "expected isolated local web-only service")

    def post(path, **data):
        return request(path, data, state["csrf"])

    manager = post("/api/managers", name=MANAGER, template="agro",
                   command_id=uuid.uuid4().hex)
    campaign = post("/api/managers/" + identifier(manager) + "/campaigns",
                    name=CAMPAIGN, template="agro", command_id=uuid.uuid4().hex)
    base = "/api/campaigns/" + identifier(campaign)
    preview = post(base + "/preview", version=campaign["version"],
                   manager_version=manager["version"])
    result = post(base + "/publish", token=preview["token"], command_id=uuid.uuid4().hex)
    require(result["receipt"]["status"] == "config_published", "publication")
    rows = [f"{number},{company}" for number, company in CONTACTS.items()]
    csv = "\n".join(["Телефон,Название", *rows, rows[0]])
    preview = post(base + "/import/preview", source="csv", text=csv,
                   mapping={"phone": "Телефон", "enterprise": "Название"})
    require((preview["accepted"], preview["duplicates"], preview["errors"]) == (2, 1, 0),
            "CSV deduplication")
    receipt = post(base + "/import", import_id=preview["import_id"])
    require(len(set(receipt["contact_ids"])) == 2, "CSV import")


def persist(state):
    managers = state["managers"]
    require(len(managers) == 1 and managers[0]["name"] == MANAGER, "fixture manager")
    campaigns = managers[0]["campaigns"]
    require(len(campaigns) == 1 and campaigns[0]["name"] == CAMPAIGN, "fixture campaign")
    base = "/api/campaigns/" + identifier(campaigns[0])
    campaign = request(base)
    require(campaign["published_manager_id"] == identifier(managers[0])
            and campaign["template"] == "agro" and campaign["published_version"] == 1
            and campaign["published_fields"], "published configuration")
    queue = request(base + "/queue")
    require(len(queue["contacts"]) == 2 and
            {c["phone"]: c["enterprise"] for c in queue["contacts"]} == CONTACTS,
            "persisted contacts")
    require(queue["runs"] == [] and queue["jobs"] == [] and queue["state"] == "idle",
            "expected idle queue")
    for endpoint in ("results", "refusals", "attempts"):
        require(request(base + "/" + endpoint)["rows"] == [], "unexpected " + endpoint)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--create", action="store_true", help="write fixture to fresh test DB")
    mode.add_argument("--persist", action="store_true", help="read back fixture after restart")
    args = parser.parse_args()
    state = readiness()
    if args.create:
        create(state)
        state = tree()
    if args.create or args.persist:
        persist(state)
        print("PASS", "create" if args.create else "persist",
              "published=1 contacts=2 runs=0 attempts=0")
    else:
        print("PASS readiness HTML JS CSS API")


if __name__ == "__main__":
    try:
        main()
    except CheckError as error:
        sys.exit(f"FAIL {error}")
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, IndexError) as error:
        sys.exit("FAIL " + type(error).__name__)
