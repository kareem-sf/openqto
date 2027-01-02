//! Bulk-loaded R*-tree spatial index backed by `rstar` (`MIT OR Apache-2.0`).

use rstar::{AABB, RTree, RTreeObject};

/// Default floating-point epsilon matching `openqto._geom_compat._EPS`.
pub const DEFAULT_EPS: f64 = 1e-9;

/// Axis-aligned bounding box entry paired with its original sequence index.
#[derive(Debug, Clone, Copy, PartialEq)]
struct IndexedBox {
    idx: usize,
    aabb: AABB<[f64; 2]>,
}

impl RTreeObject for IndexedBox {
    type Envelope = AABB<[f64; 2]>;

    #[inline]
    fn envelope(&self) -> Self::Envelope {
        self.aabb
    }
}

/// Deterministic bulk-loaded 2D R*-tree compatible with Shapely 2.x / OpenQTO `STRtree`.
#[derive(Debug, Clone)]
pub struct SpatialIndex {
    tree: RTree<IndexedBox>,
    count: usize,
}

impl SpatialIndex {
    /// Builds an R*-tree via STR bulk-loading (`RTree::bulk_load`).
    ///
    /// Degenerate, NaN, or inverted boxes (such as `(inf, inf, -inf, -inf)` for empty
    /// geometries) are skipped cleanly while preserving original indices for all valid boxes.
    #[must_use]
    pub fn from_boxes(boxes: &[(f64, f64, f64, f64)]) -> Self {
        let mut entries = Vec::with_capacity(boxes.len());
        for (idx, &(minx, miny, maxx, maxy)) in boxes.iter().enumerate() {
            if !minx.is_finite()
                || !miny.is_finite()
                || !maxx.is_finite()
                || !maxy.is_finite()
                || minx > maxx
                || miny > maxy
            {
                continue;
            }
            entries.push(IndexedBox {
                idx,
                aabb: AABB::from_corners([minx, miny], [maxx, maxy]),
            });
        }
        let tree = RTree::bulk_load(entries);
        Self {
            tree,
            count: boxes.len(),
        }
    }

    /// Number of original slots supplied at construction (including empty slots).
    #[must_use]
    pub const fn len(&self) -> usize {
        self.count
    }

    /// Returns `true` if no input geometries were supplied.
    #[must_use]
    pub const fn is_empty(&self) -> bool {
        self.count == 0
    }

    /// Queries all geometry indices whose AABB intersects `(minx, miny, maxx, maxy)`
    /// within tolerance `eps`, returned in deterministic ascending index order.
    #[must_use]
    pub fn query(&self, minx: f64, miny: f64, maxx: f64, maxy: f64, eps: f64) -> Vec<usize> {
        if !minx.is_finite()
            || !miny.is_finite()
            || !maxx.is_finite()
            || !maxy.is_finite()
            || minx > maxx
            || miny > maxy
        {
            return Vec::new();
        }
        let pad = if eps.is_finite() && eps > 0.0 {
            eps
        } else {
            0.0
        };
        let env = AABB::from_corners([minx - pad, miny - pad], [maxx + pad, maxy + pad]);
        let mut hits: Vec<usize> = self
            .tree
            .locate_in_envelope_intersecting(env)
            .map(|item| item.idx)
            .collect();
        hits.sort_unstable();
        hits
    }

    /// Runs a batch of AABB intersection queries in one call.
    #[must_use]
    pub fn batch_query(&self, queries: &[(f64, f64, f64, f64)], eps: f64) -> Vec<Vec<usize>> {
        queries
            .iter()
            .map(|&(minx, miny, maxx, maxy)| self.query(minx, miny, maxx, maxy, eps))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_linear_scan_with_eps_and_empty_slots() {
        let boxes = vec![
            (0.0, 0.0, 10.0, 10.0),
            (
                f64::INFINITY,
                f64::INFINITY,
                f64::NEG_INFINITY,
                f64::NEG_INFINITY,
            ),
            (10.0 + 5e-10, 0.0, 20.0, 10.0),
            (10.0 + 5e-6, 0.0, 20.0, 10.0),
            (500_000.0, 3_300_000.0, 500_010.0, 3_300_010.0),
        ];
        let idx = SpatialIndex::from_boxes(&boxes);
        assert_eq!(idx.len(), 5);
        assert_eq!(idx.query(0.0, 0.0, 10.0, 10.0, DEFAULT_EPS), vec![0, 2]);
        assert_eq!(
            idx.query(500_005.0, 3_300_005.0, 500_006.0, 3_300_006.0, DEFAULT_EPS),
            vec![4]
        );
        assert!(idx.query(f64::NAN, 0.0, 1.0, 1.0, DEFAULT_EPS).is_empty());
    }

    #[test]
    fn batch_query_matches_single_queries() {
        let boxes: Vec<(f64, f64, f64, f64)> = (0..200)
            .map(|i| {
                let x = f64::from(i) * 5.0;
                (x, x, x + 4.0, x + 4.0)
            })
            .collect();
        let idx = SpatialIndex::from_boxes(&boxes);
        let queries = vec![(0.0, 0.0, 12.0, 12.0), (50.0, 50.0, 60.0, 60.0)];
        let batch = idx.batch_query(&queries, DEFAULT_EPS);
        assert_eq!(batch.len(), 2);
        assert_eq!(batch[0], idx.query(0.0, 0.0, 12.0, 12.0, DEFAULT_EPS));
        assert_eq!(batch[1], idx.query(50.0, 50.0, 60.0, 60.0, DEFAULT_EPS));
    }
}
