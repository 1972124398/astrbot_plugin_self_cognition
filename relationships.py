"""Read a character's relationships across conversations without copying private memories."""

from collections import defaultdict
import re

from .cognition import MUTUAL_RELATIONS, person_names


def display_name(person, identity):
    return (identity.get("preferred_name") or identity.get("nickname") or identity.get("name")
            or next(iter(identity.get("titles", [])), "") or person["name"] or "尚未知道名字")


def name_updates(identity):
    if "name_updates" in identity:
        return identity["name_updates"]
    # Older records have no speaker ID for a name. Use only clear first-person introductions.
    updates = {}
    for field in ("name", "nickname"):
        name = identity.get(field)
        evidence = identity.get("evidence", {}).get(field, {})
        if name and re.search(
            r"(?:^|[，。！？\n])\s*(?:我叫|我的名字是|我的昵称是)\s*" + re.escape(name) + r"(?=$|[\s，。！？、；,.!?])",
            evidence.get("quote", ""),
        ):
            updates[name] = (evidence.get("updated", 0), True)
    return updates


def relation_stance(perspectives, source, target):
    ordered = sorted(perspectives, key=lambda row: (
        row["reporter"] not in (source, target), -row["updated"],
    ))
    firsthand = [row for row in ordered if row["reporter"] in (source, target)]
    decisive = firsthand or ordered
    current = decisive[0]
    statuses = {row["status"] for row in decisive}
    changed = firsthand and current["status"] == "ended" and statuses <= {"current", "ended"} and all(
        row["status"] != "current" or row["updated"] < current["updated"] for row in firsthand
    )
    return current, ordered, len(statuses) > 1 and not changed


def build_network(scope, views):
    entities = {}
    local_entities = set()
    remap = {}
    updates = defaultdict(dict)
    platform_names = {}
    for source, view in views.items():
        for person in view.get("entities", []):
            if not person["id"].startswith("user:"):
                continue
            name = person["name"]
            if name and not name.startswith(("wxid_", "user:")):
                platform_names.setdefault(person["id"], name)
            identity = view.get("portraits", {}).get(person["id"], {}).get("identity", {})
            known = updates[person["id"]]
            for name, (at, active) in name_updates(identity).items():
                key = name.casefold()
                if key not in known or (at, not active) > (known[key][0], not known[key][1]):
                    known[key] = (at, active, name)

    accounts = defaultdict(set)
    confirmed = {}
    for actor, names in updates.items():
        confirmed[actor] = [
            name for _, active, name in sorted(names.values(), reverse=True) if active
        ]
        for name in confirmed[actor]:
            accounts[name.casefold()].add(actor)

    for source, view in views.items():
        local = source == scope
        for person in view.get("entities", []):
            actor = person["id"]
            if actor == "self":
                key = actor
            elif actor.startswith("user:"):
                key = actor
            else:
                matches = {
                    match for name in [person["name"], *person.get("aliases", [])]
                    for match in accounts.get(name.casefold(), ())
                }
                key = next(iter(matches)) if len(matches) == 1 else (actor if local else source + "/" + actor)
            remap[source, actor] = key
            if local:
                local_entities.add(key)
            if local and key == actor:
                entities[key] = dict(person)
            elif key not in entities:
                names = confirmed.get(key, [])
                label = (names[0] if names else platform_names.get(key, "未确认称呼")
                         if key.startswith("user:") else person["name"])
                entities[key] = {
                    "id": key, "name": label, "display_name": label, "aliases": names,
                    "kind": "user" if key.startswith("user:") else person.get("kind", "character"),
                }

    opinions = defaultdict(dict)
    origins = defaultdict(set)
    directions = {}
    for source, view in views.items():
        for row in view.get("relations", []):
            first = remap.get((source, row["source"]))
            second = remap.get((source, row["target"]))
            if not first or not second or first == second:
                continue
            label = row["label"]
            mutual = label in MUTUAL_RELATIONS
            key = (*sorted((first, second)), label) if mutual else (first, second, label)
            directions.setdefault(key, (first, second))
            origins[key].add(source)
            for report in row.get("perspectives") or [row]:
                reporter = remap.get((source, report.get("reporter")), "")
                speaker_key = reporter or source
                old = opinions[key].get(speaker_key)
                local = source == scope
                if old and (old["updated"], not old["shared"]) >= (report["updated"], local):
                    continue
                opinions[key][speaker_key] = {
                    "reporter": reporter, "status": report.get("status", "current"), "updated": report["updated"],
                    "description": report.get("description", "") if local else "",
                    "evidence": report.get("evidence", "") if local else "", "shared": not local,
                }

    relations = []
    for key, by_reporter in opinions.items():
        first, second = directions[key]
        current, perspectives, disputed = relation_stance(by_reporter.values(), first, second)
        relations.append({
            **current, "source": first, "target": second, "label": key[2],
            "mutual": key[2] in MUTUAL_RELATIONS, "perspectives": perspectives,
            "disputed": disputed,
            "scope_count": len(origins[key]),
        })
    relations.sort(key=lambda row: row["updated"], reverse=True)
    connected = {row[key] for row in relations for key in ("source", "target")}
    connected.update(opinion["reporter"] for row in relations for opinion in row["perspectives"])
    local = views[scope]
    portraits = {}
    for actor, portrait in local.get("portraits", {}).items():
        key = remap.get((scope, actor))
        if key:
            previous = portraits.get(key, {})
            portraits[key] = {**previous, **portrait} if key == actor else {**portrait, **previous}
    history = [
        {**row, "source": remap.get((scope, row["source"]), row["source"]),
         "target": remap.get((scope, row["target"]), row["target"])}
        for row in local.get("relation_history", [])
    ]
    return {
        "entities": [person for key, person in entities.items() if key in connected or key in local_entities],
        "relations": relations,
        "portraits": portraits,
        "relation_history": history,
    }


def matching_relationships(network, actor, query):
    if not query:
        return []
    folded = query.casefold()
    names = defaultdict(set)
    for person in network["entities"]:
        for name in person_names(person):
            if name != "未确认称呼" and name.casefold() in folded:
                names[name.casefold()].add(person["id"])
    matches = []
    if names:
        alternatives = [
            r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])" if name.isascii() else re.escape(name)
            for name in sorted(names, key=len, reverse=True)
        ]
        matches = re.findall("|".join(alternatives), folded)
    named = {next(iter(names[name])) for name in matches if len(names[name]) == 1}
    asks_relationship = any(phrase in folded for phrase in (
        "什么关系", "关系怎么样", "认识谁", "跟谁是朋友", "有哪些朋友", "我们的关系", "what relationship", "who are my friends",
    ))
    corrects_relationship = any(phrase in folded for phrase in ("不是", "不再", "说错", "改口", "认错"))
    visible = {person["id"] for person in network["entities"] if person.get("display_name") != "未确认称呼"}
    rows = [
        row for row in network["relations"]
        if (not row["shared"] or {row["source"], row["target"]} <= visible)
        and (named.intersection((row["source"], row["target"]))
             or not matches and actor in (row["source"], row["target"])
             and (asks_relationship or corrects_relationship and row["label"].casefold() in folded))
    ]
    rows.sort(key=lambda row: (
        -len(named.intersection((row["source"], row["target"]))),
        actor not in (row["source"], row["target"]),
        row["status"] != "current",
        -row["updated"],
    ))
    return rows
