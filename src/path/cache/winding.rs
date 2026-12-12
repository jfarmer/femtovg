//! Classify a batch of first-edge midpoints. A k-d tree puts each subtree
//! in one sample interval. A contour can reject the interval, update it as
//! a whole, or test the remaining edges against individual samples.
//! Overlapping boxes and edges that split every group still cost O(edges × samples).
use super::{Bounds, Contour, PathCache, Point};

type Sample = ([f32; 2], u32);
type Side = (i32, u32, i32);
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

        let tree = SampleTree {
            samples: &samples,
            bounds: tree,
        };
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
            tree.visit(&samples, 1, 0, bounds, &mut |chunk, index, start, full| {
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

                    blocks.prepare(points);
                    if full
                        && chunk.len() > LEAF_SIZE
                        && safe_for_corners(bounds)
                        && blocks.scan_all(tree.bounds[index])
                    {
                        let node = Node {
                            index,
                            start,
                            len: chunk.len(),
                        };
                        tree.accumulate(node, contour, &self.points, rank, &mut output);
                        return;
                    }
                    let (winding, crossings) = if blocks.scan_ray(y) {
                        Contour::crossings_at(contour.point_pairs(&self.points), x, y)
                    } else {
                        blocks.crossings(points, x, y)
                    };
                    if crossings != 0 {
                        output.add(first, len, winding, crossings);
                        if (first..first + len).contains(&rank) {
                            output.exclude(rank, winding, crossings);
                        }
                    }
                }
            });
        }
        output.finish()
    }
}

// The containing box bounds both the edge and its samples. The difference
// of products in is_left then has magnitude at most 8e36, within f32.
fn safe_for_corners(b: Bounds) -> bool {
    b.minx >= -1e18 && b.miny >= -1e18 && b.maxx <= 1e18 && b.maxy <= 1e18
}

#[derive(Clone, Copy)]
struct Node {
    index: usize,
    start: usize,
    len: usize,
}

impl Node {
    fn is_leaf(self) -> bool {
        self.len <= LEAF_SIZE
    }

    fn samples(self, all: &[Sample]) -> &[Sample] {
        &all[self.start..self.start + self.len]
    }

    fn children(self) -> [Self; 2] {
        let left = self.len / 2;
        [
            Self {
                index: self.index * 2,
                start: self.start,
                len: left,
            },
            Self {
                index: self.index * 2 + 1,
                start: self.start + left,
                len: self.len - left,
            },
        ]
    }
}

struct SampleTree<'a> {
    samples: &'a [Sample],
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
        emit: &mut impl FnMut(&[Sample], usize, usize, bool),
    ) {
        let extent = self.bounds[index];
        if extent.maxx < query.minx || query.maxx < extent.minx || extent.maxy < query.miny || query.maxy < extent.miny
        {
            return;
        }
        let full = query.contains(extent.minx, extent.miny) && query.contains(extent.maxx, extent.maxy);
        if full || samples.len() <= LEAF_SIZE {
            emit(samples, index, start, full);
        } else {
            let (left, right) = samples.split_at(samples.len() / 2);
            self.visit(left, index * 2, start, query, emit);
            self.visit(right, index * 2 + 1, start + left.len(), query, emit);
        }
    }
    #[inline(never)]
    fn accumulate(
        &self,
        node: Node,
        contour: &Contour,
        points: &[Point],
        rank: usize,
        output: &mut WindingAccumulator<'_>,
    ) {
        let mut pairs = contour.point_pairs(points).filter(|(a, b)| a.pos.y != b.pos.y);
        // Bound scratch independently of contour length and recursion depth.
        while let Some(first) = pairs.next() {
            let mut batch = EdgeBatch([first; 32]);
            let mut count = 1;
            for pair in pairs.by_ref().take(batch.0.len() - 1) {
                batch.0[count] = pair;
                count += 1;
            }

            batch.apply(count, self, node, output);
        }
        if (node.start..node.start + node.len).contains(&rank) {
            let [sx, sy] = self.samples[rank].0;
            let (w, c) = Contour::crossings_at(contour.point_pairs(points), sx, sy);
            output.exclude(rank, w, c);
        }
    }
}

// Each recursive call only permutes the unresolved prefix. Both children
// can reuse the same buffer without copying edges or allocating per level.
struct EdgeBatch<'a>([(&'a Point, &'a Point); 32]);
impl EdgeBatch<'_> {
    // The determinant is monotone along each axis for a fixed edge.
    // None means the rectangle may contain both hits and misses.
    fn uniform((a, b): (&Point, &Point), r: Bounds) -> Option<i32> {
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

    fn apply(&mut self, count: usize, tree: &SampleTree<'_>, node: Node, output: &mut WindingAccumulator<'_>) {
        let edges = &mut self.0[..count];
        let r = tree.bounds[node.index];
        let mut active = 0;
        let (mut w, mut c) = (0, 0);
        for i in 0..edges.len() {
            match Self::uniform(edges[i], r) {
                Some(0) => {}
                Some(sign) => {
                    w += sign;
                    c += 1;
                }
                None => {
                    edges.swap(active, i);
                    active += 1;
                }
            }
        }
        if c != 0 {
            output.add(node.start, node.len, w, c);
        }
        if active == 0 {
            return;
        }

        // Probe one edge when the whole batch survived. Falling back to exact
        // tests only affects cost, even if a different edge could be resolved.
        let [left, right] = node.children();
        if node.is_leaf()
            || (active == count
                && Self::uniform(edges[0], tree.bounds[left.index]).is_none()
                && Self::uniform(edges[0], tree.bounds[right.index]).is_none())
        {
            let mut at = node.start;
            for group in node.samples(tree.samples).chunk_by(|a, b| a.0 == b.0) {
                let ([x, y], _) = group[0];
                let (w, c) = Contour::crossings_at(edges[..active].iter().copied(), x, y);
                if c != 0 {
                    output.add(at, group.len(), w, c);
                }
                at += group.len();
            }
        } else {
            self.apply(active, tree, left, output);
            self.apply(active, tree, right, output);
        }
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

    // A shared update also reaches its owner. Cancel its actual ray result.
    fn exclude(&mut self, rank: usize, w: i32, c: u32) {
        self.add(rank, 1, -w, c.wrapping_neg());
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
    ranges: Vec<(f32, f32)>,
    common: Option<(f32, f32)>,
}

impl EdgeBlocks {
    fn clear(&mut self) {
        self.ranges.clear();
        self.common = None;
    }

    fn prepare(&mut self, points: &[Point]) {
        if points.len() <= 2 * BLOCK_SIZE || !self.ranges.is_empty() {
            return;
        }
        let mut previous = points.last().unwrap();
        let (mut common_low, mut common_high) = (f32::NEG_INFINITY, f32::INFINITY);
        for block in points.chunks(BLOCK_SIZE) {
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
                let start = i * BLOCK_SIZE;
                let end = (start + BLOCK_SIZE).min(points.len());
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
