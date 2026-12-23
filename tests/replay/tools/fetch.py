"""Fetch recorder history for the replay, one day per request.

    HA_URL=http://homeassistant.example:8123 HA_TOKEN=... \
        python fetch.py OUT_DIR START_DAY DAYS UTC_OFFSET entity_id...

Writes OUT_DIR/<entity_id>.jsonl. UTC_OFFSET is the install's, e.g. +01:00,
so a request covers a local day. Attributes are kept only for the surplus
power sensor (its `curtailed`); list it with --attrs before the entities.
Nothing here names an install: the URL, token and entity ids are the caller's.
"""

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta


def main(argv):
    out, start, days, offset, *entities = argv
    attrs = set()
    if entities and entities[0] == "--attrs":
        attrs.add(entities[1])
        entities = entities[1:]
    url, token = os.environ["HA_URL"].rstrip("/"), os.environ["HA_TOKEN"]
    os.makedirs(out, exist_ok=True)
    first = date.fromisoformat(start)
    for entity in entities:
        count = 0
        with open(os.path.join(out, f"{entity}.jsonl"), "w") as handle:
            for i in range(int(days)):
                day = first + timedelta(days=i)
                query = urllib.parse.urlencode(
                    {"filter_entity_id": entity, "end_time": f"{day + timedelta(days=1)}T00:00:00{offset}"}
                )
                if entity not in attrs:
                    query += "&minimal_response&no_attributes"
                begin = urllib.parse.quote(f"{day}T00:00:00{offset}")
                request = urllib.request.Request(
                    f"{url}/api/history/period/{begin}?{query}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                rows = json.load(urllib.request.urlopen(request, timeout=90))
                for row in rows[0] if rows else []:
                    row.setdefault("entity_id", entity)
                    handle.write(json.dumps(row) + "\n")
                    count += 1
        print(entity, count, flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
