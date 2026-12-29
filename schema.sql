-- =============================================================================
-- Procedural Town Generator — PostGIS Schema
-- Compatible with PostgreSQL 12+ and PostGIS 3+
-- All geometries use a planar local-metre coordinate system (SRID 0).
-- =============================================================================

-- ---------------------------------------------------------------------------
-- Extensions
-- ---------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS postgis;

-- ---------------------------------------------------------------------------
-- towns
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS towns (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name            TEXT             NOT NULL,
    seed            INT              NOT NULL,
    params          JSONB            NOT NULL DEFAULT '{}'::jsonb,
    terrain_data    JSONB            NOT NULL DEFAULT '{}'::jsonb,
    road_network    GEOMETRY(MultiLineString, 0),
    districts       JSONB            NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ      NOT NULL DEFAULT now()
);

-- Case-insensitive unique constraint on town names
CREATE UNIQUE INDEX IF NOT EXISTS idx_towns_name_unique
    ON towns (lower(name));

-- Index for spatial queries on the road network
CREATE INDEX IF NOT EXISTS idx_towns_road_network
    ON towns USING GIST (road_network);

-- Index for fast JSONB queries on town params
CREATE INDEX IF NOT EXISTS idx_towns_params
    ON towns USING GIN (params);

-- ---------------------------------------------------------------------------
-- structures
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS structures (
    town_id         UUID        NOT NULL REFERENCES towns(id) ON DELETE CASCADE,
    building_id     INT         NOT NULL,
    zone_type       TEXT        NOT NULL,
    geom            GEOMETRY(Polygon, 0),
    center_x        REAL        NOT NULL,
    center_y        REAL        NOT NULL,
    width           REAL        NOT NULL,
    height          REAL        NOT NULL,
    angle           REAL        NOT NULL DEFAULT 0.0,
    metadata        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (town_id, building_id)
);

-- Spatial index for structures geometry (intersection, nearest-neighbour, etc.)
CREATE INDEX IF NOT EXISTS idx_structures_geom
    ON structures USING GIST (geom);

-- GIN index for fast JSONB attribute queries / enrichment lookups
CREATE INDEX IF NOT EXISTS idx_structures_metadata
    ON structures USING GIN (metadata);

-- Covering index for per-town building retrieval
CREATE INDEX IF NOT EXISTS idx_structures_town_id
    ON structures (town_id);

-- ---------------------------------------------------------------------------
-- Helper view: structures with computed centroid (convenience)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW structures_with_centroid AS
SELECT
    s.*,
    ST_X(ST_Centroid(s.geom)) AS geom_centroid_x,
    ST_Y(ST_Centroid(s.geom)) AS geom_centroid_y
FROM structures s;

-- ---------------------------------------------------------------------------
-- updated_at auto-refresh trigger for structures
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION trg_set_updated_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trig_structures_updated_at ON structures;
CREATE TRIGGER trig_structures_updated_at
    BEFORE UPDATE ON structures
    FOR EACH ROW EXECUTE FUNCTION trg_set_updated_at();
