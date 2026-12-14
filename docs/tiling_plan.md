# Canonical Tiling Architecture for Climate Data in Zarr

## 1. Objective

Replace overlapping country- or region-based Zarr stores with a
canonical spatial storage system that:

-   avoids storing the same source pixels repeatedly in overlapping
    bounding boxes;
-   supports retrieval by registered region, custom bounding box, or
    arbitrary geometry;
-   keeps data access lazy, so only the requested variables, time
    ranges, and spatial tiles are read;
-   supports multiple climate datasets with different native spatial
    resolutions, temporal frequencies, and access patterns;
-   preserves each source's native grid and values rather than forcing
    all datasets onto a common raster grid.

The central design principle is to **separate physical storage units
from logical geographic requests**. A country or operational region
should be a query against the tile catalog, not necessarily a physical
storage boundary.

## 2. Core design decisions

1.  Define one versioned geographic tiling scheme that provides a
    consistent spatial index across datasets.
2.  Store each dataset in non-overlapping geographic tiles at a tile
    size selected for that dataset.
3.  Keep registered regions as independent geometries in a region
    catalog.
4.  Resolve every request into the set of dataset tiles that intersect
    the requested geometry.
5.  Open only the required Zarr stores and preserve lazy Xarray/Dask
    execution.
6.  Assemble the selected tiles and clip or mask the result to the exact
    requested geometry.
7.  Treat hierarchical tile sizes as an optional design capability, not
    a requirement for the first implementation.

The tiling scheme defines geographic footprints and identifiers. It does
**not** require datasets to share the same pixel grid, coordinate
resolution, CRS, chunk layout, or temporal partitioning.

## 3. Geographic tiling scheme

### 3.1 Coordinate system and geometry

For the initial implementation, use a regular grid in geographic
coordinates (longitude/latitude, typically EPSG:4326).

Each tile has a deterministic footprint and belongs to a named
tiling-scheme version. Tiles at a given level must form a
non-overlapping partition of the covered domain.

A grid defined in degrees is not physically square: east-west distances
vary with latitude. It is therefore more accurate to describe these as
regular longitude/latitude tiles rather than equal-area or physically
square tiles. This is usually acceptable for indexing and partitioning
global climate rasters, but should be reconsidered if area-based
calculations or high-latitude spatial behavior make it unsuitable.

Do not reproject or resample source data merely to make it fit the
tiling scheme. The tile geometry is a spatial partitioning/indexing
device; source arrays retain their native spatial coordinates and CRS.

### 3.2 Tile ownership and boundaries

Adopt a deterministic ownership rule so that a source pixel is assigned
to exactly one tile.

A practical convention is half-open tile bounds:

-   west and south boundaries are included;
-   east and north boundaries are excluded.

In interval notation, a tile owns `[west, east) × [south, north)`. Apply
a documented exception or normalization rule to the outermost domain
boundary so that pixels on the global or study-area maximum boundary are
not lost.

For regular rectilinear grids, assign pixels using a consistent
coordinate reference point, usually the pixel center. Do not split a
source pixel across two storage tiles. Preserve the source's original
coordinate values and record the nominal tile footprint separately.

This distinction matters: a tile's geographic footprint does not imply
that the source array's first and last pixel centers coincide with the
tile boundaries.

For curvilinear or irregular grids, define and test a suitable ownership
method separately. Do not assume that a simple longitude/latitude center
lookup works for every grid topology.

### 3.3 Tile identifiers

Tile identifiers must be deterministic, readable, and independent of
floating-point formatting.

Prefer integer grid indices over names constructed directly from decimal
coordinates. For example:

-   `scheme=geo_v1/level=L0/x=.../y=...`
-   `scheme=geo_v1/level=L1/x=.../y=...`

A human-readable alias may also be stored, such as `L0_N15_W070`, but
should not be the only canonical identifier. The scheme version and
level must be part of the identifier or unambiguously represented in the
catalog.

Changing the origin, tile dimensions, boundary convention, or indexing
logic creates a new tiling-scheme version. Do not silently redefine
existing tile IDs.

## 4. Optional hierarchical tile sizes

A hierarchical scheme may be useful when datasets differ substantially
in native spatial resolution, data volume, and retrieval patterns. For
example, a coarse global reanalysis may be stored in relatively large
geographic tiles, while a high-resolution regional product may benefit
from smaller tiles.

One possible hierarchy could use parent tiles subdivided into exact
integer multiples, such as a 5° parent subdivided into 2.5° children,
then 1.25° grandchildren. These values are examples only; they should
not be adopted without benchmarking.

The hierarchy should be treated as a **suggestion and an extensibility
option**, not a fixed requirement or an immediate implementation
dependency.

### 4.1 How to choose a tile size

Do not choose tile dimensions from native spatial resolution alone.
Consider at least:

-   **Native spatial resolution and grid structure:** the number of
    source pixels that would fall into a tile, whether tile edges
    interact awkwardly with the source grid, and whether the source is
    regular, curvilinear, or irregular.
-   **Data volume:** bytes per variable, number of variables, dtype,
    compression ratio, and the amount of time data stored in each tile.
-   **Temporal access patterns:** whether users commonly request a few
    days, a season, a year, or the full historical record; whether the
    dataset is append-only; and whether time partitioning is useful.
-   **Geographic access patterns:** whether requests usually cover
    countries, subnational regions, small project areas, or arbitrary
    local bounding boxes; whether requests are concentrated in a few
    regions or distributed globally.
-   **Retrieval and computation overhead:** number of objects opened,
    metadata requests, S3 request cost and latency, bytes read beyond
    the requested area, Dask task count, and memory pressure during
    assembly.
-   **Operational considerations:** expected update frequency,
    concurrency, write patterns, and ease of regenerating or repairing a
    tile.

A smaller tile reduces spatial over-fetching for local requests, but
increases the number of objects, metadata operations, and scheduling
tasks. A larger tile reduces object count and can work well for
broad-area retrieval, but may cause unnecessary data reads for small
requests. The best choice is a balance based on measured workloads.

### 4.2 Dataset-specific levels

Allow each dataset (or dataset version) to use the tile level that best
fits its characteristics. A coarse product and a high-resolution product
do not need to use the same level.

If a hierarchy is adopted, each child tile must be an exact spatial
subdivision of its parent. The common hierarchy provides consistent
geographic boundaries and parent-child relationships, but it does not
require storing the same dataset redundantly at both parent and child
levels.

Avoid routinely storing duplicate parent and child copies of the same
dataset. Select one storage level per dataset/version unless there is a
measured operational reason to maintain additional materialized
representations.

The retrieval API should hide these choices. A request for a country or
geometry should work regardless of which tile level a dataset uses.

### 4.3 When not to use a hierarchy

A single tile size per dataset may be simpler and entirely sufficient
if:

-   the dataset's access patterns are relatively uniform;
-   a suitable tile size performs acceptably for both local and regional
    requests;
-   the additional catalog and maintenance complexity of multiple levels
    is not justified;
-   tile sizes can be tuned independently for each dataset without
    needing parent-child relationships.

Start with a simple scheme and add hierarchy only when benchmarks or
operational requirements demonstrate a benefit.

## 5. Storage layout

A straightforward initial layout is one Zarr store per dataset version
and spatial tile:

``` text
s3://<bucket>/<dataset>/
    version=<dataset_version>/
        scheme=<tiling_scheme_version>/
            level=<level>/
                tile_id=<tile_id>.zarr/
```

For example:

``` text
s3://climate-data/era5/
    version=v1/
        scheme=geo_v1/
            level=L0/
                tile_id=...zarr/
```

The exact directory convention can be adjusted to match the team's
existing bucket organization. The important requirements are that the
dataset version, tiling scheme, tile level, and tile identity can be
determined unambiguously.

Keep temporal partitioning optional at first. If a dataset contains a
long time series and users commonly retrieve short periods, partitioning
by year or another time interval may reduce unnecessary reads. However,
too many temporal partitions can increase object count and metadata
overhead. Evaluate spatial and temporal partitioning together.

Zarr chunking and, where supported, sharding are separate from
geographic tile size:

-   **Geographic tiles** define the physical spatial partition of the
    dataset.
-   **Zarr chunks** define the units used for array access and
    computation.
-   **Shards** group chunks into larger storage objects, where supported
    by the chosen Zarr format and implementation.

Tune these dimensions independently. Do not assume that one geographic
tile should correspond to one chunk or one shard.

Zarr v3 may be a good target for new stores where the required Xarray,
Zarr, codec, and cloud-storage ecosystem is compatible. Validate the
complete read/write stack before standardizing on it. Retain Zarr v2
where compatibility or operational constraints require it.

## 6. Metadata catalogs

Use a catalog to map logical requests to physical storage locations. A
GeoParquet-based catalog is a reasonable lightweight starting point; a
spatial database may become useful if concurrent updates, transactional
behavior, or high-volume interactive queries become important.

### 6.1 Tile catalog

Suggested fields:

  Field                              Purpose
  ---------------------------------- ----------------------------------------
  `tile_id`                          Canonical unique tile identifier
  `scheme_id`                        Tiling-scheme version
  `level`                            Tile level, if hierarchy is used
  `x_index`, `y_index`               Integer grid indices
  `geometry`                         Tile footprint
  `west`, `south`, `east`, `north`   Bounding coordinates
  `parent_tile_id`                   Parent reference, if hierarchy is used

### 6.2 Dataset-tile catalog

This catalog links dataset versions to the tile stores that actually
exist.

  Field                      Purpose
  -------------------------- -------------------------------------------------
  `dataset_id`               Dataset name or identifier
  `dataset_version`          Source or processing version
  `tile_id`                  Tile containing this dataset partition
  `storage_uri`              Zarr store URI
  `variables`                Variables available in the store
  `time_start`, `time_end`   Available temporal coverage
  `native_crs`               Source coordinate reference system
  `grid_type`                Regular, curvilinear, irregular, etc.
  `spatial_resolution`       Native or effective resolution metadata
  `status`                   Available, incomplete, failed, deprecated, etc.
  `created_at`               Store creation timestamp

Store the selected tile level here, directly or through the linked tile
record. This allows different datasets to use different levels.

### 6.3 Region catalog

Keep named regions independent from physical tile boundaries.

Suggested fields:

  -----------------------------------------------------------------------
  Field                               Purpose
  ----------------------------------- -----------------------------------
  `region_id`                         Stable region identifier

  `name`                              Human-readable name

  `region_type`                       Country, department, municipality,
                                      project area, etc.

  `geometry`                          Region polygon or multipolygon

  `crs`                               Geometry CRS

  `version`                           Region-boundary version

  `source`                            Boundary source or provenance
  -----------------------------------------------------------------------

A region can intersect any number of tiles. Changes to administrative
boundaries should update the region catalog without requiring the
climate data to be re-tiled.

## 7. Request abstraction

Expose a single interface for registered regions, bounding boxes, and
arbitrary geometries.

Illustrative API:

``` python
store.open_region(
    "bolivia",
    dataset="era5",
    variables=["t2m", "tp"],
    time=slice("2020-01-01", "2020-12-31"),
)

store.open_bbox(
    lon_min=-70,
    lat_min=-20,
    lon_max=-60,
    lat_max=-10,
    dataset="chirps",
    variables=["precip"],
    time=slice("2020-01-01", "2020-12-31"),
)

store.open_geometry(
    geometry,
    crs="EPSG:4326",
    dataset="chirts",
    variables=["temperature"],
    time=slice("2020-01-01", "2020-12-31"),
)
```

These signatures are illustrative; the final API should use consistent
argument names and types.

All request types should resolve to a common internal representation
containing:

-   normalized request geometry;
-   request CRS;
-   dataset and dataset version;
-   requested variables;
-   requested time interval;
-   desired output clipping behavior.

Validate geometries and coordinate ranges early. Make longitude
conventions explicit (for example, `[-180, 180]` versus `[0, 360]`) and
define how antimeridian-crossing requests are handled.

## 8. Retrieval workflow

A request should follow these steps:

1.  **Normalize the request.** Resolve a region ID to its current
    geometry, validate a supplied geometry or bounding box, and
    normalize CRS and longitude conventions.
2.  **Resolve dataset metadata.** Identify the requested dataset
    version, available variables, temporal coverage, native grid
    information, and tile level.
3.  **Find intersecting tiles.** Query the tile catalog using the
    request geometry and the level used by that dataset.
4.  **Check availability.** Match intersecting tile IDs to the
    dataset-tile catalog and identify missing or incomplete coverage.
5.  **Open stores lazily.** Open only the required Zarr stores,
    selecting requested variables and time ranges as early as practical.
6.  **Assemble spatial data.** Combine compatible tile arrays while
    preserving their native coordinates and metadata.
7.  **Clip or mask.** Apply the requested geometry to the assembled
    result according to a documented pixel inclusion rule.
8.  **Return the result.** Return an Xarray Dataset or DataArray backed
    by lazy Dask arrays where possible.

The same request interface should work whether the dataset uses a single
tile size or a hierarchical level.

## 9. Lazy Xarray and Dask access

Use Xarray's Zarr integration and preserve laziness during retrieval.
For example:

``` python
ds = xr.open_zarr(
    store_uri,
    chunks="auto",
)
```

The exact `open_zarr` options will depend on the Zarr version, storage
backend, and chunk layout.

Important practices:

-   Select variables and time ranges as early as possible.
-   Avoid calling `.compute()` or `.load()` inside the
    request-resolution layer.
-   Avoid converting arrays to NumPy during spatial assembly.
-   Avoid reading full tiles merely to discover their dimensions when
    metadata can provide that information.
-   Keep the returned object lazy so downstream computations can decide
    when and where to execute.
-   Be aware that opening a Zarr store may read metadata even when the
    array values remain unread.

A retrieval function should generally construct a lazy computation
graph, not execute the full data read.

## 10. Combining spatial tiles

Use Xarray combination methods appropriate to the actual coordinate
layout. `xr.combine_by_coords` may work for compatible rectilinear
grids; `xr.concat` or a more explicit assembly routine may be preferable
when the layout is known.

Before combining stores, validate:

-   compatible CRS and spatial coordinate conventions;
-   consistent dimension names and coordinate ordering;
-   compatible variable names, dtypes, units, and attributes;
-   compatible calendars and time coordinates;
-   expected temporal coverage;
-   absence of unintended duplicate spatial coordinates.

Do not assume that matching tile footprints imply pixel-wise alignment.
Two datasets may use the same geographic tile boundaries while retaining
different native grids.

Do not silently regrid or interpolate mismatched datasets during
retrieval. If regridding is required, expose it as an explicit
processing operation with a documented target grid and method.

Avoid relying on a generic `drop_duplicates` operation to resolve
boundary overlaps. Duplicate or conflicting coordinates should be
prevented by the tile ownership rule and validated during ingestion. If
duplicates are encountered, treat them as a data-quality issue unless a
documented reconciliation rule applies.

## 11. Geometry clipping and boundary behavior

After selecting and assembling the required tiles, clip or mask the
output to the requested geometry.

For raster data, define whether a pixel is included when:

-   its center lies inside the geometry; or
-   its footprint intersects the geometry.

Center-based inclusion is often simpler and consistent with center-based
tile ownership. Intersection-based inclusion may be preferable for some
area-based analyses but can include pixels whose centers lie outside the
region. Choose deliberately and document the behavior.

For Xarray raster workflows, `rioxarray` can be used where the data has
compatible spatial dimensions and CRS metadata. Ensure spatial
dimensions and CRS are correctly declared before clipping.

Preserve nodata semantics. Do not convert missing cells to zero unless
zero is a valid and intended value.

### 11.1 Neighbor and halo pixels

Non-overlapping storage does not mean every computation can operate
independently on isolated tiles.

Spatial operations such as convolutions, neighborhood statistics,
interpolation, terrain derivatives, and some machine-learning models may
require neighboring pixels beyond the requested tile boundary. Support
temporary halos by reading the necessary neighboring pixels or tiles,
performing the operation, and trimming the halo from the final result.

Halos are an execution concern; they do not require overlapping
permanent storage.

## 12. Important edge cases

Plan and test for:

-   geometries crossing the antimeridian;
-   longitude conventions of `[-180, 180]` and `[0, 360]`;
-   geometries on tile boundaries;
-   geometries partly or entirely outside dataset coverage;
-   invalid or empty geometries;
-   missing tiles or incomplete temporal coverage;
-   ascending versus descending latitude coordinates;
-   different CRS and grid types;
-   duplicate or conflicting coordinate values;
-   temporal calendars, leap days, and differing timestamp conventions;
-   source pixels whose centers fall exactly on tile boundaries;
-   regions whose boundaries change over time.

The API should return clear coverage information or raise a specific
error when requested data is unavailable. Avoid silently returning
incomplete results without indicating the missing coverage.

## 13. Ingestion and tile creation

For each dataset/version:

1.  Read source metadata and determine its native grid, CRS, spatial
    resolution, variables, and temporal coverage.
2.  Select an appropriate geographic tile size using expected data
    volume and access patterns, not resolution alone.
3.  Assign each source pixel or grid cell to exactly one tile using the
    documented ownership convention.
4.  Preserve native coordinate values, source metadata, units, and
    nodata behavior.
5.  Write each tile to its Zarr store using a chunk layout tuned for
    expected access and computation.
6.  Validate the written tile and register it in the dataset-tile
    catalog.
7.  Record provenance, processing version, and ingestion status.

Do not resample source data solely to align it with tile boundaries. If
a source pixel grid does not align with the geographic tile grid, assign
whole pixels according to the ownership rule and retain the original
pixel coordinates.

For incremental datasets, define how new time steps are appended or
written. Ensure that concurrent writers cannot corrupt the same store
and that incomplete writes are not marked as available in the catalog.

## 14. Validation and performance benchmarking

Before migrating all existing data, benchmark representative workloads.

Include at least:

-   a broad country-scale request;
-   a subnational or project-region request;
-   a small custom bounding box;
-   an arbitrary polygon;
-   a short time interval;
-   a long historical time interval;
-   a request spanning multiple tiles;
-   a request near tile boundaries.

Measure:

-   number of Zarr stores opened;
-   metadata and object-store request counts;
-   bytes read versus bytes required by the requested subset;
-   time to construct the lazy dataset;
-   time to compute a representative downstream operation;
-   Dask task count and scheduler overhead;
-   peak memory use;
-   ingestion and incremental-update time;
-   storage footprint and object count.

Test several candidate tile sizes for representative datasets. If
considering a hierarchy, compare it with a single-level design using the
same workload set. Keep the simplest design that meets performance and
operational requirements.

Validate numerical equivalence against the existing overlapping stores.
Compare coordinate values, time coverage, variable values, nodata masks,
and clipped regional outputs. Any differences should be explained by
documented boundary or ingestion rules.

## 15. Migration plan

### Phase 1 --- Define the spatial index

-   Choose the initial CRS, grid origin, tile dimensions, and boundary
    ownership convention.
-   Define stable integer-based tile identifiers and a tiling-scheme
    version.
-   Generate the tile catalog.
-   Decide whether the initial implementation needs one level only. Keep
    the schema extensible for parent-child relationships without
    requiring a hierarchy immediately.

### Phase 2 --- Build metadata catalogs

-   Create tile, dataset-tile, and region catalogs.
-   Register existing datasets and their metadata.
-   Store each dataset's chosen tile size or level.
-   Validate spatial intersections and catalog lookups.

### Phase 3 --- Prototype ingestion

-   Select one representative dataset at a time.
-   Partition it into non-overlapping tiles without resampling its
    native grid.
-   Write Zarr stores and register them only after validation.
-   Test reads for country, bounding-box, and arbitrary-geometry
    requests.

### Phase 4 --- Implement the request API

-   Implement `open_region`, `open_bbox`, and `open_geometry`.
-   Resolve requests through the catalogs.
-   Open only the intersecting stores and requested variables/time
    ranges.
-   Preserve lazy Xarray/Dask behavior.

### Phase 5 --- Implement assembly and clipping

-   Combine tiles with explicit coordinate validation.
-   Apply geometry clipping or masking.
-   Handle missing coverage and boundary cases.
-   Add optional halo retrieval for neighborhood operations where
    needed.

### Phase 6 --- Benchmark and tune

-   Benchmark representative geographic and temporal workloads.
-   Tune geographic tile size, temporal partitioning, Zarr chunks, and
    sharding independently.
-   Consider hierarchical tile levels only if measured performance
    justifies the additional complexity.

### Phase 7 --- Migrate progressively

-   Migrate datasets incrementally.
-   Run old and new retrieval paths in parallel for validation.
-   Compare results and performance.
-   Switch production consumers dataset by dataset.
-   Retire old overlapping stores only after all required workflows have
    been validated.

## 16. Recommended initial scope

For the first implementation, prioritize:

1.  a versioned, non-overlapping geographic tiling scheme;
2.  one tile size per dataset, chosen using native grid characteristics,
    expected data volume, and real access patterns;
3.  separate tile, dataset-tile, and region catalogs;
4.  a unified request API for registered regions, bounding boxes, and
    arbitrary geometries;
5.  lazy Xarray/Dask opening and spatial assembly;
6.  explicit boundary, clipping, and missing-coverage behavior;
7.  benchmarks against the current overlapping-store approach.

Keep hierarchical levels as a possible later optimization. The
architecture should be able to represent parent-child tile
relationships, but the first implementation should not commit to a fixed
hierarchy or fixed tile dimensions before representative workloads have
been measured.
