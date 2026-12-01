"""Numeric features from one already projected historical view."""

from decimal import Decimal, InvalidOperation, localcontext

from app.analytics.historical_snapshot import TEAMS, _elapsed_seconds, _sha256
from app.analytics.snapshot_views import VIEWS


GLOBAL_FEATURES = (
    "radiant_net_worth", "dire_net_worth", "net_worth_lead_radiant_minus_dire",
    "radiant_total_xp", "dire_total_xp", "xp_lead_radiant_minus_dire",
    "radiant_level_sum", "dire_level_sum", "radiant_last_hits_sum", "dire_last_hits_sum",
    "radiant_item_entry_count", "dire_item_entry_count",
    "radiant_observed_global_position_count", "dire_observed_global_position_count",
)
POV_FEATURES = (
    "own_team_spread", "visible_enemy_count", "visible_enemy_with_position_count", "hidden_enemy_count",
    "nearest_visible_enemy_distance", "enemy_last_seen_position_count", "max_enemy_last_seen_age_seconds",
)
FEATURES = (*GLOBAL_FEATURES, *POV_FEATURES)
FEATURES_BY_VIEW = {view: POV_FEATURES if team else GLOBAL_FEATURES for view, team in VIEWS.items()}


def _numeric(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Expected an exact finite number or NULL.")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("Expected an exact finite number or NULL.") from error
    if not number.is_finite():
        raise ValueError("Expected an exact finite number or NULL.")
    return value if isinstance(value, int) else number


def _integer(value, *, minimum=0):
    number = _numeric(value)
    if number is None or number < minimum or number != int(number):
        raise ValueError("Expected a nonnegative integer identity/count.")
    return int(number)


def _sum(values):
    if any(value is None for value in values):
        return None
    numbers = [Decimal(value) for value in values]
    with localcontext() as context:
        context.prec = max(v.adjusted() for v in numbers) - min(v.as_tuple().exponent for v in numbers) + len(str(len(numbers))) + 2
        return sum(numbers, Decimal(0))


def _roster(players, record):
    if len(players) != 10:
        raise ValueError("Global aggregates require a complete ten-hero roster.")
    for field, minimum in (("player_slot", 0), ("hero_id", 1)):
        if len({_integer(player[field], minimum=minimum) for player in players}) != 10:
            raise ValueError("Global hero identities must be unique.")
    if any(sum(player["team"] == team for player in players) != 5 for team in TEAMS):
        raise ValueError("Global roster must contain five Radiant and five Dire heroes.")
    if any((p["source"], p["source_match_id"]) != (record["match"]["source"], record["match"]["source_match_id"]) for p in players):
        raise ValueError("Global player belongs to another match.")
    return {team: [player for player in players if player["team"] == team] for team in TEAMS}


def extract_projected_features(record: dict) -> tuple[dict, dict, dict]:
    """Aggregate a validated exact projection, with availability in separate mappings."""
    view, observations = record["view"], record["observations"]
    sha = record["replay_sha256"]
    features = dict.fromkeys(FEATURES_BY_VIEW[view])
    statuses = dict.fromkeys(features, "MISSING_VALUE")
    source_statuses = {}

    def payload(channel, features):
        observation = observations.get(channel)
        status = observation["status"] if observation else "CHANNEL_ABSENT"
        if status != "AVAILABLE":
            for feature in features:
                statuses[feature] = status
            return None
        return observation["values"]

    def put(feature, value, missing="MISSING_COMPONENT"):
        features[feature] = value
        statuses[feature] = "AVAILABLE" if value is not None else missing

    team = VIEWS[view]
    if team is None:
        economy = payload("economy", GLOBAL_FEATURES[:6])
        if economy is not None:
            for field in ("radiant_net_worth", "dire_net_worth", "radiant_total_xp", "dire_total_xp"):
                value = economy[field]
                if value is not None and value < 0:
                    raise ValueError("Economic totals cannot be negative.")
                put(field, value, "MISSING_VALUE")
            for radiant, dire, lead in (("radiant_net_worth", "dire_net_worth", GLOBAL_FEATURES[2]),
                                        ("radiant_total_xp", "dire_total_xp", GLOBAL_FEATURES[5])):
                put(lead, _elapsed_seconds(Decimal(economy[radiant]), Decimal(economy[dire]))
                    if economy[radiant] is not None and economy[dire] is not None else None)
        heroes = payload("heroes", GLOBAL_FEATURES[6:12])
        if heroes is not None:
            for own, players in _roster(heroes["players"], record).items():
                for field in ("level", "last_hits"):
                    values = [None if p[field] is None else _integer(p[field]) for p in players]
                    put(f"{own.lower()}_{'level' if field == 'level' else 'last_hits'}_sum", _sum(values))
                for player in players:
                    if player["items"] is not None:
                        slots = [_integer(item["inventory_slot"]) for item in player["items"]]
                        if len(slots) != len(set(slots)):
                            raise ValueError("Duplicate inventory slot in one hero snapshot.")
                put(f"{own.lower()}_item_entry_count", None if any(p["items"] is None for p in players)
                    else sum(len(p["items"]) for p in players))
        spatial = payload("spatial_global", GLOBAL_FEATURES[12:])
        if spatial is not None:
            if "replay_sha256" in spatial and _sha256(spatial["replay_sha256"]) != sha:
                raise ValueError("Spatial replay SHA differs from the timeline identity.")
            for own, players in _roster(spatial["players"], record).items():
                for player in players:
                    x, y, status, life = (player[field] for field in ("x", "y", "position_status", "life_state"))
                    if (x is None) != (y is None) or (status == "OBSERVED") != (x is not None) or (x is not None and life != 0):
                        raise ValueError("Inconsistent GLOBAL position/life status.")
                    if life is not None:
                        _integer(life)
                    if status == "HERO_NOT_ALIVE" and life in (None, 0):
                        raise ValueError("HERO_NOT_ALIVE requires a nonzero life state.")
                put(f"{own.lower()}_observed_global_position_count", sum(p["position_status"] == "OBSERVED" for p in players))
            source_statuses["spatial_global"] = [{"player_slot": p["player_slot"], "position_status": p["position_status"]}
                                                  for p in spatial["players"]]
    else:
        pov = payload("pov", POV_FEATURES[:5])
        if pov is not None:
            for feature in POV_FEATURES[:5]:
                value = pov[team][feature]
                if value is not None and (value < 0 or (feature.endswith("_count") and _integer(value) > 5)):
                    raise ValueError("Invalid Team POV count/distance.")
                put(feature, value, "MISSING_VALUE")
            source_statuses["pov"] = {field: pov[team][field] for field in ("own_team_spread_status", "nearest_visible_enemy_status")}
        enemies = payload("pov_enemy_positions", POV_FEATURES[5:])
        if enemies is not None:
            if any(_sha256(enemy["replay_sha256"]) != sha for enemy in enemies[team]):
                raise ValueError("Enemy observation replay SHA differs from the timeline identity.")
            seen = [enemy for enemy in enemies[team] if enemy["last_seen_status"] in ("LAST_SEEN", "OBSERVED_NOW")]
            put("enemy_last_seen_position_count", len(seen))
            put("max_enemy_last_seen_age_seconds", max((e["last_seen_age_at_requested_time_seconds"] for e in seen), default=None),
                "NO_CONFIRMED_LAST_SEEN")
            source_statuses["pov_enemy_positions"] = [{field: enemy[field] for field in (
                "enemy_player_slot", "visibility_state", "current_position_status", "last_seen_status",
            )} for enemy in enemies[team]]
    return features, statuses, source_statuses
