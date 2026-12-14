//! Classify a batch of first-edge midpoints. A k-d tree puts each subtree
//! in one sample interval. A contour can reject the interval, update it as
//! a whole, or resume at the first disputed edge in smaller groups.
//! Overlapping boxes and edges that split every group still cost O(edges × samples).
use super::{Bounds, Contour, PathCache, Point, PointPairsIter, Side};

type Sample = ([f32; 2], u32);
const LEAF_SIZE: usize = 16;
const BLOCK_SIZE: usize = 16;

impl PathCache {
    pub(super) fn indexed_contour_sides(&self) -> Vec<Side> {
        if self.points.len() > i32::MAX as usize || self.contours.len() > u32::MAX as usize {
            let boxes: Vec<_> = self.contours.iter().map(|c| c.bounds(&self.points)).collect();
            return self.direct_contour_sides(&boxes);
        }
        let mut sides = vec![(0i32, 0u32, 0); self.contours.len()];
        let mut samples = Vec::with_capacity(self.contours.len());
        for (i, contour) in self.contours.iter().enumerate() {
            let points = &self.points[contour.point_range.clone()];
            if points.len() < 3 {
                continue;
            }
            let (a, b) = (points[0].pos, points[1].pos);
            let (x, y) = ((a.x + b.x) * 0.5, (a.y + b.y) * 0.5);
            sides[i].2 = if Contour::polygon_area(points) > 0.0 { -1 } else { 1 };
            samples.push(([x, y], i as u32));
        }

        if samples.is_empty() {
            return sides;
        }
        let mut root = [Bounds::default(); 2];
        let mut nodes = Vec::new();
        let tree = if samples.len() <= LEAF_SIZE {
            &mut root[..]
        } else {
            nodes.resize(
                2 * samples.len().div_ceil(LEAF_SIZE).next_power_of_two(),
                Bounds::default(),
            );
            &mut nodes[..]
        };
        SampleTree::build(&mut samples, 0, tree, 1);

        let tree = SampleTree { bounds: tree };
        let mut output = WindingAccumulator {
            samples: &samples,
            sides,
            has_updates: false,
        };
        let mut blocks = EdgeBlocks::default();
        // Visit sources in sample order so the position of the excluded owner
        // is known even when several samples have identical coordinates.
        for (rank, &(_, owner)) in samples.iter().enumerate() {
            let contour = &self.contours[owner as usize];
            if contour.degenerate {
                continue;
            }
            let bounds = contour.bounds(&self.points);
            let points = &self.points[contour.point_range.clone()];

            blocks.clear();
            tree.visit(
                &samples,
                1,
                0,
                bounds,
                0,
                &mut |chunk, index, start, full, mut edge_start| {
                    if full && safe_for_corners(bounds) {
                        blocks.prepare(points, samples.len());
                        let extent = tree.bounds[index];
                        if blocks.scan_all(extent) {
                            let (end, w, c) = uniform_prefix(points, edge_start, extent);
                            output.add_excluding(start..start + chunk.len(), rank, w, c);
                            if end == points.len() {
                                return Visit::Handled;
                            }
                            if chunk.len() > LEAF_SIZE {
                                return Visit::Descend(end);
                            }
                            edge_start = end;
                        }
                    }
                    let mut rest = chunk;
                    while let Some(&([x, y], i)) = rest.first() {
                        if i == owner || (!full && !bounds.contains(x, y)) {
                            rest = &rest[1..];
                            continue;
                        }
                        let mut len = 1;
                        while len < rest.len() && rest[len].0 == [x, y] {
                            len += 1;
                        }
                        let first = start + chunk.len() - rest.len();
                        rest = &rest[len..];

                        blocks.prepare(points, samples.len());
                        let (winding, crossings) = if blocks.scan_ray(y) {
                            Contour::crossings_at(
                                PointPairsIter {
                                    curr: edge_start,
                                    points,
                                },
                                x,
                                y,
                            )
                        } else {
                            // A prefix is consumed only when every ray touches every block.
                            debug_assert_eq!(edge_start, 0);
                            blocks.crossings(points, x, y)
                        };
                        output.add_excluding(first..first + len, rank, winding, crossings);
                    }
                    Visit::Handled
                },
            );
        }
        output.finish()
    }
}

// The containing box bounds both the edge and its samples. The difference
// of products in is_left then has magnitude at most 8e36, within f32.
fn safe_for_corners(b: Bounds) -> bool {
    b.minx >= -1e18 && b.miny >= -1e18 && b.maxx <= 1e18 && b.maxy <= 1e18
}

enum Visit {
    Handled,
    Descend(usize),
}

struct SampleTree<'a> {
    bounds: &'a [Bounds],
}

impl SampleTree<'_> {
    // Keep both child ranges in the sample array and store tight bounds
    // in heap order. A query can emit a contained subtree as one slice.
    fn build(samples: &mut [Sample], axis: usize, tree: &mut [Bounds], node: usize) -> Bounds {
        let other = axis ^ 1;
        let compare = |a: &Sample, b: &Sample| {
            a.0[axis]
                .total_cmp(&b.0[axis])
                .then_with(|| a.0[other].total_cmp(&b.0[other]))
        };
        let extent = if samples.len() <= LEAF_SIZE {
            samples.sort_unstable_by(compare);
            Bounds::from_points(samples.iter().map(|&([x, y], _)| (x, y)))
        } else {
            let mid = samples.len() / 2;
            samples.select_nth_unstable_by(mid, compare);
            let (left, right) = samples.split_at_mut(mid);
            let a = Self::build(left, other, tree, node * 2);
            let b = Self::build(right, other, tree, node * 2 + 1);
            Bounds {
                minx: a.minx.min(b.minx),
                miny: a.miny.min(b.miny),
                maxx: a.maxx.max(b.maxx),
                maxy: a.maxy.max(b.maxy),
            }
        };
        tree[node] = extent;
        extent
    }

    fn visit(
        &self,
        samples: &[Sample],
        index: usize,
        start: usize,
        query: Bounds,
        mut edge_start: usize,
        emit: &mut impl FnMut(&[Sample], usize, usize, bool, usize) -> Visit,
    ) {
        let extent = self.bounds[index];
        if extent.maxx < query.minx || query.maxx < extent.minx || extent.maxy < query.miny || query.maxy < extent.miny
        {
            return;
        }
        let full = query.contains(extent.minx, extent.miny) && query.contains(extent.maxx, extent.maxy);
        if samples.len() <= LEAF_SIZE {
            emit(samples, index, start, full, edge_start);
            return;
        }
        if full {
            match emit(samples, index, start, true, edge_start) {
                Visit::Handled => return,
                Visit::Descend(end) => edge_start = end,
            }
        }
        let (left, right) = samples.split_at(samples.len() / 2);
        self.visit(left, index * 2, start, query, edge_start, emit);
        self.visit(right, index * 2 + 1, start + left.len(), query, edge_start, emit);
    }
}

// All samples agree up to the first ambiguous edge. Children resume there.
fn uniform_prefix(points: &[Point], mut edge_start: usize, bounds: Bounds) -> (usize, i32, u32) {
    let (mut w, mut c) = (0, 0);
    for edge in (PointPairsIter {
        curr: edge_start,
        points,
    }) {
        let Some(sign) = uniform(edge, bounds) else { break };
        w += sign;
        c += u32::from(sign != 0);
        edge_start += 1;
    }
    (edge_start, w, c)
}

// The determinant is monotone along each axis for a fixed edge.
// None means the rectangle may contain both hits and misses.
fn uniform((a, b): (&Point, &Point), r: Bounds) -> Option<i32> {
    if a.pos.y == b.pos.y {
        return Some(0);
    }
    let up = a.pos.y < b.pos.y;
    let (lo, hi, sign) = if up {
        (a.pos.y, b.pos.y, 1)
    } else {
        (b.pos.y, a.pos.y, -1)
    };
    if r.maxy < lo || r.miny >= hi {
        return Some(0);
    }
    let (best, worst) = if (b.pos.x > a.pos.x) == up {
        (r.maxy, r.miny)
    } else {
        (r.miny, r.maxy)
    };
    let hit = |x, y| {
        let d = Point::is_left(a, b, x, y);
        if up {
            d > 0.
        } else {
            d < 0.
        }
    };
    if !hit(r.minx, best) {
        Some(0)
    } else if lo <= r.miny && r.maxy < hi && hit(r.maxx, worst) {
        Some(sign)
    } else {
        None
    }
}

// Store interval differences in the output rows, leaving orientation intact.
// Subtracting at the end of a range requires modular arithmetic until finish.
struct WindingAccumulator<'a> {
    samples: &'a [Sample],
    sides: Vec<Side>,
    has_updates: bool,
}

impl WindingAccumulator<'_> {
    fn add(&mut self, start: usize, len: usize, w: i32, c: u32) {
        self.has_updates = true;
        let samples = self.samples;
        let sides = &mut self.sides;
        let first = &mut sides[samples[start].1 as usize];
        first.0 = first.0.wrapping_add(w);
        first.1 = first.1.wrapping_add(c);
        if let Some(&(_, owner)) = samples.get(start + len) {
            let end = &mut sides[owner as usize];
            end.0 = end.0.wrapping_sub(w);
            end.1 = end.1.wrapping_sub(c);
        }
    }

    // A shared update may include its owner, even among coincident samples.
    #[inline(always)]
    fn add_excluding(&mut self, range: std::ops::Range<usize>, rank: usize, w: i32, c: u32) {
        if c == 0 {
            return;
        }
        self.add(range.start, range.len(), w, c);
        if range.contains(&rank) {
            self.add(rank, 1, -w, c.wrapping_neg());
        }
    }

    fn finish(self) -> Vec<Side> {
        let Self {
            samples,
            mut sides,
            has_updates,
        } = self;
        if !has_updates {
            return sides;
        }
        let (mut w, mut c) = (0i32, 0u32);
        for &([x, y], i) in samples {
            let row = &mut sides[i as usize];
            w = w.wrapping_add(row.0);
            c = c.wrapping_add(row.1);
            // A NaN midpoint is never inside a box, but its contour can still
            // contribute to other samples. Discard only this output.
            (row.0, row.1) = if x.is_nan() || y.is_nan() { (0, 0) } else { (w, c) };
        }
        sides
    }
}

// Adjacent edges often occupy a narrow vertical band. Build the ranges
// only when another contour actually queries this one.
#[derive(Default)]
struct EdgeBlocks {
    block_size: usize,
    ranges: Vec<(f32, f32)>,
    common: Option<(f32, f32)>,
}

impl EdgeBlocks {
    fn clear(&mut self) {
        self.ranges.clear();
        self.common = None;
    }

    fn prepare(&mut self, points: &[Point], samples: usize) {
        if points.len() <= 2 * BLOCK_SIZE || !self.ranges.is_empty() {
            return;
        }
        self.build(points, samples);
    }

    #[inline(never)]
    fn build(&mut self, points: &[Point], samples: usize) {
        // Bound scratch by the number of queries, even for a single very long outline.
        self.block_size = BLOCK_SIZE.max(points.len().div_ceil(samples));
        self.ranges.reserve_exact(points.len().div_ceil(self.block_size));
        let mut previous = points.last().unwrap();
        let (mut common_low, mut common_high) = (f32::NEG_INFINITY, f32::INFINITY);
        for block in points.chunks(self.block_size) {
            let (mut low, mut high) = (previous.pos.y, previous.pos.y);
            for point in block {
                low = low.min(point.pos.y);
                high = high.max(point.pos.y);
            }
            self.ranges.push((low, high));
            common_low = common_low.max(low);
            common_high = common_high.min(high);
            previous = block.last().unwrap();
        }
        // Rays in the intersection touch every block, so skip the block tests.
        if common_low < common_high {
            self.common = Some((common_low, common_high));
        }
    }

    fn scan_all(&self, b: Bounds) -> bool {
        self.ranges.is_empty() || self.common.is_some_and(|(lo, hi)| lo <= b.miny && b.maxy < hi)
    }

    fn scan_ray(&self, y: f32) -> bool {
        self.ranges.is_empty() || self.common.is_some_and(|(lo, hi)| lo <= y && y < hi)
    }

    fn crossings(&self, points: &[Point], x: f32, y: f32) -> (i32, u32) {
        let mut total = (0, 0);
        for (i, &(low, high)) in self.ranges.iter().enumerate() {
            if low <= y && y < high {
                let start = i * self.block_size;
                let end = (start + self.block_size).min(points.len());
                let prev = if start == 0 { points.len() - 1 } else { start - 1 };
                let block = &points[start..end];
                let edges = std::iter::once(&points[prev]).chain(block).zip(block);
                let (w, c) = Contour::crossings_at(edges, x, y);
                total.0 += w;
                total.1 += c;
            }
        }
        total
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn winding_prefix_keeps_the_first_disputed_edge() {
        use crate::{Path, Transform2D};

        // A long shared prefix, then edges that split successively smaller groups.
        // The first sample also occurs in a second contour.
        for reverse in [false, true] {
            let mut path = Path::new();
            path.move_to(0., 0.);
            path.line_to(2., 0.);
            path.line_to(128., 0.);
            for i in 0..=256 {
                let x = if reverse { i } else { 256 - i };
                path.line_to(x as f32 * 0.5, if i % 2 == 0 { 10. } else { 0. });
            }
            path.close();
            for i in 1..=64 {
                path.move_to(0., 0.);
                path.line_to(2. * i as f32, 0.);
                path.line_to(0., 10.);
                path.close();
            }
            let cache = PathCache::new(path.verbs(), &Transform2D::identity(), 0.25, 0.01);
            let boxes: Vec<_> = cache.contours.iter().map(|c| c.bounds(&cache.points)).collect();
            assert_eq!(
                cache.indexed_contour_sides(),
                cache.direct_contour_sides(&boxes),
                "reverse={reverse}"
            );
        }
    }

    #[test]
    fn horizontal_edges_never_split_a_group() {
        let a = Point::new(0., -0., Default::default());
        let b = Point::new(1., 0., Default::default());
        let bounds = Bounds::from_points([(0., -1.), (1., 1.)]);
        assert_eq!(uniform((&a, &b), bounds), Some(0));
        assert_eq!(uniform((&b, &a), bounds), Some(0));
    }

    #[test]
    fn uniform_crossings_agree_near_rounded_edges() {
        const SEED: u32 = 0xcf40_a71e;
        let mut state = SEED;
        let mut coord = || {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            (state as i32 % 1000) as f32 / 7.
        };
        for case in 0..600 {
            let a = Point::new(coord(), coord(), Default::default());
            let b = Point::new(coord(), coord(), Default::default());
            let x = (a.pos.x + b.pos.x) * 0.5;
            let y = (a.pos.y + b.pos.y) * 0.5;
            for (x, y) in [(a.pos.x, a.pos.y), (x, y), (b.pos.x, b.pos.y)] {
                let lo = (x.next_down(), y.next_down());
                let hi = (x.next_up(), y.next_up());
                for edge in [(&a, &b), (&b, &a)] {
                    for r in [Bounds::from_points([lo, hi]), Bounds::from_points([(x, y)])] {
                        if let Some(sign) = uniform(edge, r) {
                            for (px, py) in [
                                (x, y),
                                (r.minx, r.miny),
                                (r.maxx, r.maxy),
                                (r.minx, r.maxy),
                                (r.maxx, r.miny),
                            ] {
                                assert_eq!(
                                    (sign, u32::from(sign != 0)),
                                    Contour::crossings_at(std::iter::once(edge), px, py),
                                    "seed={SEED:#x}, case={case}, sample=({px},{py})"
                                );
                            }
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn long_contour_uses_at_most_one_edge_range_per_sample() {
        let mut blocks = EdgeBlocks::default();
        for n in [769, 1024, 65536] {
            let points: Vec<_> = (0..n)
                .map(|i| Point::new((i % 97) as f32, (i % 257) as f32, Default::default()))
                .collect();
            blocks.clear();
            blocks.prepare(&points, 48);
            assert!(blocks.ranges.capacity() <= 48);
            for y in [0., 1., 15., 16., 127., 255., 256.] {
                let edges = std::iter::once(points.last().unwrap()).chain(&points).zip(&points);
                assert_eq!(
                    blocks.crossings(&points, 32., y),
                    Contour::crossings_at(edges, 32., y),
                    "n={n}, y={y}"
                );
            }
        }
    }
}
