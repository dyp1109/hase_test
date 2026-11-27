#!/usr/bin/env python3
"""Build SQLite from the official Hang Seng branch locator XML (stdlib only)."""
import argparse
import hashlib
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_URL = "https://www.hangseng.com/content/wpb/hase/en_hk/configuration/json/banking/branch_list/_jcr_content/upload/file.json"


def snake(name):
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def as_dict(element):
    if not list(element):
        return (element.text or "").strip()
    result = {}
    for child in element:
        result.setdefault(child.tag, []).append(as_dict(child))
    return {key: values[0] if len(values) == 1 else values for key, values in result.items()}


def build(source, destination):
    raw = source.read_bytes()
    root = ET.fromstring(raw)
    sites = root.findall("./Branch/Site")
    if root.tag != "BranchList" or not sites:
        raise ValueError("Expected a BranchList XML document containing locations")
    fields = sorted({child.tag for site in sites for child in site if not list(child)})
    if len({snake(field) for field in fields}) != len(fields):
        raise ValueError("Source field names collide after conversion to SQL columns")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Build separately so a failed import leaves the previous database intact.
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.unlink(missing_ok=True)
    try:
        with sqlite3.connect(temporary) as db:
            db.execute("PRAGMA foreign_keys = ON")
            columns = ", ".join(quote(snake(field)) + " TEXT" for field in fields)
            db.execute(f"CREATE TABLE locations (id INTEGER PRIMARY KEY, {columns}, raw_xml TEXT NOT NULL)")
            db.execute("CREATE TABLE machines (id INTEGER PRIMARY KEY, location_id INTEGER NOT NULL REFERENCES locations(id), terminal_id TEXT, machine_type TEXT, raw_json TEXT NOT NULL)")
            db.execute("CREATE TABLE lookup_entries (id INTEGER PRIMARY KEY, category TEXT NOT NULL, code TEXT, name_en TEXT, name_zh TEXT, name_cn TEXT, raw_json TEXT NOT NULL)")
            db.execute("CREATE TABLE source_metadata (source_url TEXT, source_file TEXT, sha256 TEXT, imported_at_utc TEXT, location_count INTEGER)")
            db.execute("CREATE TABLE field_mapping (xml_field TEXT PRIMARY KEY, sql_column TEXT NOT NULL)")
            db.executemany("INSERT INTO field_mapping VALUES (?, ?)", [(field, snake(field)) for field in fields])
            names = ["id"] + [snake(field) for field in fields] + ["raw_xml"]
            insert = f"INSERT INTO locations ({', '.join(map(quote, names))}) VALUES ({', '.join('?' for _ in names)})"
            for location_id, site in enumerate(sites, 1):
                values = [(site.findtext(field) or "").strip() for field in fields]
                db.execute(insert, [location_id, *values, ET.tostring(site, encoding="unicode")])
                for machine in site.findall("./Machines/Machine"):
                    db.execute("INSERT INTO machines (location_id, terminal_id, machine_type, raw_json) VALUES (?, ?, ?, ?)",
                               (location_id, machine.findtext("TerminalID"), machine.findtext("TypeOfMachine"), json.dumps(as_dict(machine), ensure_ascii=False)))
            # Includes nested district definitions and dictionaries for services,
            # currencies, accessibility, functions, machines, and networks.
            for section in root:
                if section.tag == "Branch":
                    continue
                for entry in section.iter():
                    scalar = {child.tag: (child.text or "").strip() for child in entry if not list(child)}
                    code_key = next((key for key in scalar if key.endswith("Code")), None)
                    if not code_key and list(entry):
                        continue
                    def label(language):
                        return next((value for key, value in scalar.items() if key.endswith(language) and "Remark" not in key and "Symbol" not in key), None)
                    db.execute("INSERT INTO lookup_entries (category, code, name_en, name_zh, name_cn, raw_json) VALUES (?, ?, ?, ?, ?, ?)",
                               (section.tag + "/" + entry.tag, scalar.get(code_key) if code_key else (entry.text or "").strip(), label("EN"), label("ZH"), label("CN"), json.dumps(as_dict(entry), ensure_ascii=False)))
            db.execute("CREATE INDEX locations_sub_district_idx ON locations(sub_district)")
            db.execute("CREATE INDEX locations_site_code_idx ON locations(site_code)")
            db.execute("CREATE INDEX lookup_category_code_idx ON lookup_entries(category, code)")
            db.execute("INSERT INTO source_metadata VALUES (?, ?, ?, ?, ?)",
                       (SOURCE_URL, source.name, hashlib.sha256(raw).hexdigest(), datetime.now(timezone.utc).isoformat(), len(sites)))
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("SQLite integrity check failed")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("SQLite foreign key check failed")
        temporary.replace(destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    print(f"Imported {len(sites)} locations into {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "data/hang_seng_branch_list.xml")
    parser.add_argument("--db", type=Path, default=ROOT / "data/branches.sqlite")
    args = parser.parse_args()
    build(args.source, args.db)
