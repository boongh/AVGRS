import assert from 'node:assert/strict';
import test from 'node:test';
import { computeDagLayout, routeStructuralEdge, routeInformationalEdge, NODE_HEIGHT, NODE_WIDTH } from '../src/components/graph/dagLayout.ts';

function graph(ids, links) {
  const nodes = [...ids].map((node_id, created_at) => ({ node_id, created_at }));
  const edges = links.map(([parent_node_id, child_node_id]) => ({ parent_node_id, child_node_id }));
  return { nodes, edges };
}

function layout({ nodes, edges }, options) {
  return computeDagLayout(nodes, edges, options);
}

function positions(result) {
  return [...result.nodeMap].map(([id, {x, y}]) => [id, x, y]).sort();
}

test('the default separates interleaved lineages and ignores informational links', () => {
  const data = graph('aAbBcC', ['ab', 'AB', 'bc', 'BC']);
  const result = layout(data);
  const a = result.nodeMap.get('a');
  const A = result.nodeMap.get('A');
  assert.ok(A.y - a.y >= NODE_HEIGHT + 64);
  assert.ok(result.nodeMap.get('b').x > a.x + NODE_WIDTH);
  assert.equal(result.nodeMap.get('c').y, a.y);
  const shuffled = { nodes: data.nodes.toReversed(), edges: data.edges.toReversed() };
  assert.deepEqual(positions(layout(shuffled, {
    informationalEdges: [{ source_node_id: 'a', target_node_id: 'C', active: true }],
  })), positions(result));
});

test('backward sweep untangles roots that a single forward sort leaves crossed', () => {
  const data = graph('abcxy', ['ax', 'cx', 'cy', 'by']);
  const { nodeMap } = layout(data);
  const y = id => nodeMap.get(id).y;
  assert.ok((y('b') - y('c')) * (y('c') - y('a')) > 0);
  assert.ok((y('x') - y('y')) * (y('a') - y('b')) > 0);
});

test('long edges travel through clear gaps and merge at distinct ports', () => {
  const data = graph('abcde', ['ab', 'bc', 'cd', 'de', 'ae']);
  const result = layout(data);
  const n = id => result.nodeMap.get(id);
  const direct = routeStructuralEdge(n('d'), n('e'), result);
  const skip = routeStructuralEdge(n('a'), n('e'), result);
  assert.notEqual(direct.split(' ').at(-1), skip.split(' ').at(-1));
  for (const path of [skip, routeInformationalEdge(n('e'), n('a'), result).path]) {
    assert.ok(!/NaN|Infinity/.test(path));
    for (const id of 'bcd') {
      const card = n(id);
      const spans = [...path.matchAll(/(\d+(?:\.\d+)?) H (\d+(?:\.\d+)?)/g)];
      assert.ok(spans.some(([,y,x]) => (+x === card.x || +x === card.x + NODE_WIDTH) &&
        (+y < card.y || +y > card.y + NODE_HEIGHT)), path);
    }
  }
});

test('appending a child leaves existing chains in place', () => {
  const old = layout(graph('aAbB', ['ab', 'AB']));
  const next = layout(graph('aAbBc', ['ab', 'AB', 'bc']), { previousPositions: old.nodeMap });
  assert.deepEqual(positions(next).filter(([id]) => id !== 'c'), positions(old));
});

test('empty, isolated, filtered and network layouts stay usable', () => {
  assert.equal(layout(graph('', [])).nodes.length, 0);
  const data = graph('abcdefghijkl', ['za']);
  const result = layout(data);
  assert.equal(result.nodes.length, 12);
  assert.ok(result.height < 8 * NODE_HEIGHT);
  assert.equal(layout(data, {mode:'network'}).nodes.length, 12);
});

// Compare the vertical order at both ends of every inter-column gutter.
// Edges sharing a port or meeting at a card are not crossings.
function countCrossings(layout) {
  const gutters = new Map();
  let total = 0;
  for (const { from, lanes, to } of layout.layered.routes.values()) {
    let start = from;
    for (const end of [...lanes, to]) {
      const segments = gutters.get(start.rank) ?? [];
      for (const [a, b] of segments) {
        if ((a - start.y) * (b - end.y) < 0) total++;
      }
      segments.push([start.y, end.y]);
      gutters.set(start.rank, segments);
      start = end;
    }
  }
  return total;
}

test('the ten-node arena graph has no structural crossings, including during live growth', () => {
  const data = graph('0123456789', ['14','24','25','26','37','47','48','69','79']);
  assert.equal(countCrossings(layout(data)), 0);
  let previous;
  for (let size = 1; size <= 10; size++) {
    previous = layout({
      nodes: data.nodes.slice(0, size),
      edges: data.edges.filter(e => Number(e.child_node_id) < size),
    }, { previousPositions: previous?.nodeMap });
    assert.equal(countCrossings(previous), 0, 'arena size ' + size);
  }
});

test('wide fans and deep merges leave space between cards and routing lanes', () => {
  const nodes = Array.from({length: 140}, (_, i) => ({ node_id: String(i), created_at: i }));
  const edges = [];
  for (let i = 1; i < nodes.length; i++) {
    for (const parent of new Set([i < 18 ? 0 : i - 1, Math.floor(i / 2)])) {
      edges.push({parent_node_id: String(parent), child_node_id: String(i)});
    }
  }
  const result = layout({ nodes, edges });
  assert.equal(result.nodes.length, nodes.length);
  assert.equal(result.layered.routes.size, edges.length);
  let laneCount = 0;
  for (const { from, lanes, to } of result.layered.routes.values()) {
    assert.ok(from.rank < to.rank);
    laneCount += lanes.length;
    for (const lane of lanes) {
      for (const card of result.nodes) {
        if (card.rank === lane.rank) {
          assert.ok(lane.y < card.y || lane.y > card.y + NODE_HEIGHT);
        }
      }
    }
  }
  assert.ok(laneCount <= 16 * (nodes.length + edges.length));
  for (const col of result.layered.columns.values()) {
    for (let i = 1; i < col.length; i++) {
      assert.ok(col[i].y >= col[i-1].y + NODE_HEIGHT);
    }
  }
});
