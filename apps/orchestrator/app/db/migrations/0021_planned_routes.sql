-- Saved walking routes. GeoJSON coordinates are [longitude, latitude].
-- Additive only; application repositories enforce finite values and payload caps.

CREATE TABLE IF NOT EXISTS movement_planned_routes (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    name           TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 80),
    profile        TEXT NOT NULL DEFAULT 'foot' CHECK (profile = 'foot'),
    waypoints_json TEXT NOT NULL
                   CHECK (json_valid(waypoints_json) AND json_type(waypoints_json) = 'array'),
    geometry_json  TEXT NOT NULL
                   CHECK (json_valid(geometry_json) AND json_type(geometry_json) = 'object'),
    steps_json     TEXT NOT NULL DEFAULT '[]'
                   CHECK (json_valid(steps_json) AND json_type(steps_json) = 'array'),
    distance_m     REAL NOT NULL CHECK (distance_m >= 0),
    duration_s     INTEGER NOT NULL CHECK (duration_s >= 0),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_movement_planned_routes_user_created
    ON movement_planned_routes(user_id, created_at DESC);
