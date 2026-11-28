"""Export GeoNames HK places sorted by primary name to data/hk_places_coord.csv.

Run from the repository root: python3 scripts/extract_hk_places_coord.py
Duplicates mean equal primary names after trimming and ignoring case;
alternate-name collisions are not included.
"""

import argparse
import csv
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIELDS = [
    "place", "duplicate_count", "latitude", "longitude", "feature_class",
    "feature_code", "geoname_id", "ascii_name", "alternate_names",
    "admin1_code", "modified_date", "source_line",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "data/HK/HK.txt")
    parser.add_argument("--output", type=Path, default=ROOT / "data/hk_places_coord.csv")
    args = parser.parse_args()

    places = []
    with args.input.open(encoding="utf-8", newline="") as source:
        for line, row in enumerate(csv.reader(source, delimiter="\t"), 1):
            if len(row) != 19:
                raise ValueError(f"Line {line}: expected 19 fields, got {len(row)}")
            places.append(dict(zip(
                FIELDS,
                [row[1], 0, row[4], row[5], row[6], row[7], row[0],
                 row[2], row[3], row[10], row[18], line],
            )))

    counts = Counter(place["place"].strip().casefold() for place in places)
    for place in places:
        place["duplicate_count"] = counts[place["place"].strip().casefold()]
    places.sort(key=lambda place: (
        place["place"].strip().casefold(), place["feature_code"],
        int(place["geoname_id"]),
    ))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # BOM helps spreadsheet applications recognize Chinese names as UTF-8.
    with args.output.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(places)
    print(f"{args.output}: {len(places)} records")
    print(f"Duplicate name groups: {sum(count > 1 for count in counts.values())}")


if __name__ == "__main__":
    main()
