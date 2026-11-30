PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS historical_matches (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_match_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NULL,
    team_a_name TEXT NOT NULL,
    team_b_name TEXT NOT NULL,
    team_a_source_id TEXT NULL,
    team_b_source_id TEXT NULL,
    winner_name TEXT NULL,
    winner_source_id TEXT NULL,
    winner_side TEXT NULL,
    tournament_name TEXT NULL,
    tournament_source_id TEXT NULL,
    league_name TEXT NULL,
    league_source_id TEXT NULL,
    series_name TEXT NULL,
    series_source_id TEXT NULL,
    raw_stage_label TEXT NULL,
    competitive_stage TEXT NOT NULL,
    normalized_round TEXT NOT NULL,
    best_of INTEGER NULL,
    status TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    UNIQUE (source, source_match_id)
);

CREATE TABLE IF NOT EXISTS historical_dota_games (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_game_id TEXT NOT NULL,
    parent_series_source_id TEXT NULL,
    linked_historical_match_id TEXT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NULL,
    team_a_name TEXT NOT NULL,
    team_b_name TEXT NOT NULL,
    team_a_source_id TEXT NULL,
    team_b_source_id TEXT NULL,
    winner_side TEXT NULL,
    game_number INTEGER NULL,
    best_of INTEGER NULL,
    team_a_series_wins_before INTEGER NULL,
    team_b_series_wins_before INTEGER NULL,
    team_a_side TEXT NOT NULL,
    patch TEXT NULL,
    draft_complete INTEGER NOT NULL,
    tournament_name TEXT NULL,
    tournament_source_id TEXT NULL,
    league_name TEXT NULL,
    league_source_id TEXT NULL,
    raw_stage_label TEXT NULL,
    ingested_at TEXT NOT NULL,
    UNIQUE (source, source_game_id)
);

CREATE TABLE IF NOT EXISTS historical_draft_actions (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_game_id TEXT NOT NULL,
    action_order INTEGER NOT NULL,
    action_kind TEXT NOT NULL CHECK (action_kind IN ('pick', 'ban')),
    team_side TEXT NOT NULL,
    team_source_id TEXT NULL,
    hero_id INTEGER NOT NULL,
    UNIQUE (game_id, action_order),
    FOREIGN KEY (game_id) REFERENCES historical_dota_games (id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS historical_dota_player_final_stats (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_game_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    player_slot INTEGER NULL,
    team_side TEXT NOT NULL,
    team_source_id TEXT NULL,
    hero_id INTEGER NOT NULL,
    kills INTEGER NULL,
    deaths INTEGER NULL,
    assists INTEGER NULL,
    net_worth INTEGER NULL,
    last_hits INTEGER NULL,
    denies INTEGER NULL,
    gpm INTEGER NULL,
    xpm INTEGER NULL,
    level INTEGER NULL,
    hero_damage INTEGER NULL,
    tower_damage INTEGER NULL,
    hero_healing INTEGER NULL,
    final_item_ids_json TEXT NOT NULL,
    UNIQUE (game_id, account_id),
    FOREIGN KEY (game_id) REFERENCES historical_dota_games (id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS historical_dota_advantage_points (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_game_id TEXT NOT NULL,
    metric TEXT NOT NULL CHECK (metric IN ('gold', 'xp')),
    source_index INTEGER NOT NULL,
    source_time_value TEXT NULL,
    normalized_time_seconds INTEGER NULL,
    time_semantics_status TEXT NOT NULL CHECK (
        time_semantics_status IN ('normalized_seconds', 'source_index_unstable')
    ),
    value REAL NOT NULL,
    UNIQUE (game_id, metric, source_index),
    FOREIGN KEY (game_id) REFERENCES historical_dota_games (id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS players (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_player_id TEXT NOT NULL,
    name TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source, source_player_id)
);

CREATE TABLE IF NOT EXISTS team_organizations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_team_id TEXT NOT NULL,
    name TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source, source_team_id)
);

CREATE TABLE IF NOT EXISTS roster_snapshots (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_snapshot_id TEXT NOT NULL,
    organization_id TEXT NOT NULL,
    source_context TEXT NULL,
    tournament_source_id TEXT NULL,
    tournament_name TEXT NULL,
    observed_at TEXT NOT NULL,
    valid_from TEXT NULL,
    valid_until TEXT NULL,
    player_roster_fingerprint TEXT NOT NULL,
    staff_roster_fingerprint TEXT NULL,
    ingested_at TEXT NOT NULL,
    UNIQUE (source, source_snapshot_id),
    FOREIGN KEY (organization_id) REFERENCES team_organizations (id)
);

CREATE TABLE IF NOT EXISTS roster_memberships (
    id TEXT PRIMARY KEY,
    roster_snapshot_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('player', 'coach')),
    player_id TEXT NULL,
    source TEXT NOT NULL,
    source_member_id TEXT NULL,
    member_name TEXT NOT NULL,
    position_index INTEGER NOT NULL,
    FOREIGN KEY (roster_snapshot_id) REFERENCES roster_snapshots (id)
        ON DELETE CASCADE,
    FOREIGN KEY (player_id) REFERENCES players (id),
    CHECK (role != 'player' OR player_id IS NOT NULL),
    CHECK (role != 'coach' OR player_id IS NULL)
);

CREATE INDEX IF NOT EXISTS idx_historical_matches_tournament_context
ON historical_matches (source, tournament_source_id, ended_at, started_at);

CREATE INDEX IF NOT EXISTS idx_historical_dota_games_source
ON historical_dota_games (source, source_game_id);

CREATE INDEX IF NOT EXISTS idx_historical_dota_games_started
ON historical_dota_games (started_at, source, source_game_id);

CREATE INDEX IF NOT EXISTS idx_historical_dota_games_completed
ON historical_dota_games (ended_at, started_at, source, source_game_id);

CREATE INDEX IF NOT EXISTS idx_historical_draft_actions_game
ON historical_draft_actions (game_id, action_order);

CREATE INDEX IF NOT EXISTS idx_historical_dota_player_final_stats_game
ON historical_dota_player_final_stats (game_id, team_side, account_id);

CREATE INDEX IF NOT EXISTS idx_historical_dota_advantage_points_game
ON historical_dota_advantage_points (game_id, metric, source_index);

CREATE INDEX IF NOT EXISTS idx_players_source_identity
ON players (source, source_player_id);

CREATE INDEX IF NOT EXISTS idx_team_organizations_source_identity
ON team_organizations (source, source_team_id);

CREATE INDEX IF NOT EXISTS idx_roster_snapshots_organization
ON roster_snapshots (organization_id, observed_at);

CREATE INDEX IF NOT EXISTS idx_roster_snapshots_available
ON roster_snapshots (observed_at, valid_from, valid_until);

CREATE INDEX IF NOT EXISTS idx_roster_snapshots_player_fingerprint
ON roster_snapshots (player_roster_fingerprint);

CREATE INDEX IF NOT EXISTS idx_roster_memberships_player
ON roster_memberships (player_id, roster_snapshot_id);

CREATE INDEX IF NOT EXISTS idx_roster_memberships_role
ON roster_memberships (role, roster_snapshot_id);
