"""Which old scenes feed each new scene (greedy cover), and what stays uncovered."""
import geopandas as gpd


def plan(new: gpd.GeoDataFrame, old: gpd.GeoDataFrame, min_gain: float = 0.005, max_gap: float = 0.0) -> dict:
    olds = old.set_index("scene").geometry
    out = {}
    for _, r in new.iterrows():
        g, left, srcs = r.geometry, r.geometry, []
        while left.area > 0:
            # most area added first; ties go to the smaller old box (the same-name one)
            gain = {s: round(left.intersection(x).area, 9) for s, x in olds.items() if s not in srcs}
            s = max(gain, key=lambda k: (gain[k], -olds[k].area))
            if gain[s] / g.area < min_gain:
                break
            srcs.append(s)
            left = left.difference(olds[s])
        gap = round(left.area / g.area, 4)
        out[r.scene] = {"bbox": [float(r.minx), float(r.miny), float(r.maxx), float(r.maxy)],
                        "sources": srcs, "gap": gap,
                        "status": "migrate" if gap <= max_gap else "skipped"}
    return out
