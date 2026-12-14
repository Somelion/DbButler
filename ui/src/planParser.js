// Reads a PostgreSQL EXPLAIN plan into a node tree with per-node figures
// and a summary, for PlanStats.jsx. DbButler's own code, in place of an
// outside plan visualiser: it understands both shapes the app holds —
// EXPLAIN text output (Explain, auto_explain text) and EXPLAIN (FORMAT JSON)
// (What-if, auto_explain json) — with or without ANALYZE / BUFFERS.
//
// parsePlan(source) -> { root, nodes, summary } | null
//   nodes: every node in plan order (depth-first), each
//     { id, depth, label, startupCost, totalCost, planRows, actualRows,
//       loops, actualTotalMs, neverExecuted, buffers, temp, rowsRemoved,
//       spill, workersLaunched, children, inclusiveMs, selfMs, selfCost,
//       selfBuffers, misestimate }
//   summary: { analyzed, planningMs, executionMs, totalCost, rows,
//     buffers, temp, jitFunctions, jitMs, nodeCount }

const emptyBuffers = () => ({ hit: 0, read: 0, dirtied: 0, written: 0 });
const emptyTemp = () => ({ read: 0, written: 0 });

function newNode(label) {
  return {
    label,
    startupCost: null,
    totalCost: null,
    planRows: null,
    actualRows: null,
    loops: null,
    actualTotalMs: null,
    neverExecuted: false,
    buffers: null,
    temp: null,
    rowsRemoved: 0,
    spill: false,
    workersLaunched: null,
    children: [],
  };
}

const num = (value) => (value == null || value === "" ? null : Number(value));

// --- Text format ----------------------------------------------------------

const COST = /\(cost=([\d.]+)\.\.([\d.]+) rows=([\d.]+) width=\d+\)/;
const ACTUAL = /\(actual (?:time=([\d.]+)\.\.([\d.]+) )?rows=([\d.]+) loops=(\d+)\)/;
const NEVER = /\(never executed\)/;
const HEADER_START = /\s+\((?:cost=|actual |never executed)/;

function isNodeHeader(text) {
  return COST.test(text) || ACTUAL.test(text) || NEVER.test(text);
}

// "shared hit=1 read=2 dirtied=3 written=4, temp read=5 written=6"
function parseBuffersLine(text, into) {
  for (const part of text.split(",")) {
    const group = part.trim().match(/^(shared|local|temp)\s+(.*)$/);
    if (!group) continue;
    const values = Object.fromEntries(
      [...group[2].matchAll(/(\w+)=(\d+)/g)].map(([, key, value]) => [key, Number(value)])
    );
    if (group[1] === "shared") {
      into.buffers = into.buffers ?? emptyBuffers();
      for (const key of ["hit", "read", "dirtied", "written"]) into.buffers[key] += values[key] ?? 0;
    } else if (group[1] === "temp") {
      into.temp = into.temp ?? emptyTemp();
      into.temp.read += values.read ?? 0;
      into.temp.written += values.written ?? 0;
    }
  }
}

function parseHeader(text) {
  const cut = text.search(HEADER_START);
  const node = newNode((cut >= 0 ? text.slice(0, cut) : text).trim());
  const cost = text.match(COST);
  if (cost) {
    node.startupCost = num(cost[1]);
    node.totalCost = num(cost[2]);
    node.planRows = num(cost[3]);
  }
  const actual = text.match(ACTUAL);
  if (actual) {
    node.actualTotalMs = num(actual[2]);
    node.actualRows = num(actual[3]);
    node.loops = num(actual[4]);
  }
  node.neverExecuted = NEVER.test(text);
  return node;
}

function applyDetail(node, text) {
  let match;
  if ((match = text.match(/^Buffers:\s*(.*)$/))) parseBuffersLine(match[1], node);
  else if ((match = text.match(/^Rows Removed by (?:Filter|Join Filter|Index Recheck):\s*(\d+)/)))
    node.rowsRemoved += Number(match[1]);
  else if (/^Sort Method:.*\bDisk:/.test(text) || /^Sort Method: external/.test(text)) node.spill = true;
  else if ((match = text.match(/^Batches:\s*(\d+)/)) && Number(match[1]) > 1) node.spill = true;
  else if ((match = text.match(/^Workers Launched:\s*(\d+)/))) node.workersLaunched = Number(match[1]);
}

function parseText(source) {
  const lines = source.replace(/\t/g, "    ").split(/\r?\n/);
  const summary = { planningMs: null, executionMs: null, jitFunctions: null, jitMs: null };
  const stack = []; // { node, indent }
  let root = null;
  let rootIndent = 0;
  let current = null; // node that detail lines belong to
  let section = null; // summary section once past the tree ("planning", "jit", …)

  for (const raw of lines) {
    if (!raw.trim() || /^\s*QUERY PLAN\s*$/.test(raw) || /^\s*-+\s*$/.test(raw) || /^\s*\(\d+ rows?\)\s*$/.test(raw))
      continue;
    const indent = raw.length - raw.trimStart().length;
    const text = raw.trim();
    const arrow = text.startsWith("->");

    if (!root) {
      if (!isNodeHeader(text)) continue;
      root = parseHeader(arrow ? text.slice(2) : text);
      rootIndent = indent;
      stack.push({ node: root, indent });
      current = root;
      continue;
    }

    if (arrow && section === null) {
      const node = parseHeader(text.slice(2));
      while (stack.length > 1 && stack[stack.length - 1].indent >= indent) stack.pop();
      stack[stack.length - 1].node.children.push(node);
      stack.push({ node, indent });
      current = node;
      continue;
    }

    // A line at the root's own indent ends the tree: the summary follows.
    if (indent <= rootIndent) {
      let match;
      if ((match = text.match(/^Planning Time:\s*([\d.]+)/))) summary.planningMs = Number(match[1]);
      else if ((match = text.match(/^Execution Time:\s*([\d.]+)/))) summary.executionMs = Number(match[1]);
      section = text.replace(/:.*$/, "").toLowerCase();
      current = null;
      continue;
    }

    if (section === "jit") {
      let match;
      if ((match = text.match(/^Functions:\s*(\d+)/))) summary.jitFunctions = Number(match[1]);
      else if ((match = text.match(/^Timing:.*\bTotal\s+([\d.]+)\s*ms/))) summary.jitMs = Number(match[1]);
      continue;
    }
    if (section !== null || !current) continue;
    applyDetail(current, text);
  }
  return root ? { root, summary } : null;
}

// --- JSON format ----------------------------------------------------------

function jsonLabel(plan) {
  let type = plan["Node Type"] ?? "?";
  if (type === "Aggregate" && plan.Strategy === "Hashed") type = "HashAggregate";
  else if (type === "Aggregate" && plan.Strategy === "Sorted") type = "GroupAggregate";
  // "Hash Join" + Join Type "Left" reads "Hash Left Join", as in text output.
  if (plan["Join Type"] && plan["Join Type"] !== "Inner" && / Join$/.test(type))
    type = type.replace(/ Join$/, ` ${plan["Join Type"]} Join`);
  if (plan["Parallel Aware"]) type = `Parallel ${type}`;
  let label = type;
  if (plan["Index Name"]) label += ` using ${plan["Index Name"]}`;
  if (plan["Relation Name"]) {
    const relation = plan.Schema ? `${plan.Schema}.${plan["Relation Name"]}` : plan["Relation Name"];
    label += ` on ${relation}`;
    if (plan.Alias && plan.Alias !== plan["Relation Name"]) label += ` ${plan.Alias}`;
  } else if (plan["CTE Name"]) label += ` on ${plan["CTE Name"]}`;
  else if (plan["Function Name"]) label += ` on ${plan["Function Name"]}`;
  if (plan["Subplan Name"]) label = `${plan["Subplan Name"]} → ${label}`;
  return label;
}

function fromJsonNode(plan) {
  const node = newNode(jsonLabel(plan));
  node.startupCost = num(plan["Startup Cost"]);
  node.totalCost = num(plan["Total Cost"]);
  node.planRows = num(plan["Plan Rows"]);
  if (plan["Actual Loops"] != null) {
    node.loops = num(plan["Actual Loops"]);
    node.actualRows = num(plan["Actual Rows"]);
    node.actualTotalMs = num(plan["Actual Total Time"]);
    node.neverExecuted = node.loops === 0;
  }
  if (plan["Shared Hit Blocks"] != null) {
    node.buffers = {
      hit: plan["Shared Hit Blocks"] ?? 0,
      read: plan["Shared Read Blocks"] ?? 0,
      dirtied: plan["Shared Dirtied Blocks"] ?? 0,
      written: plan["Shared Written Blocks"] ?? 0,
    };
  }
  if (plan["Temp Read Blocks"] || plan["Temp Written Blocks"]) {
    node.temp = { read: plan["Temp Read Blocks"] ?? 0, written: plan["Temp Written Blocks"] ?? 0 };
  }
  node.rowsRemoved =
    (plan["Rows Removed by Filter"] ?? 0) +
    (plan["Rows Removed by Join Filter"] ?? 0) +
    (plan["Rows Removed by Index Recheck"] ?? 0);
  node.spill = plan["Sort Space Type"] === "Disk" || (plan["Hash Batches"] ?? 1) > 1;
  node.workersLaunched = num(plan["Workers Launched"]);
  node.children = (plan.Plans ?? []).map(fromJsonNode);
  return node;
}

function parseJson(parsed) {
  const top = Array.isArray(parsed) ? parsed[0] : parsed;
  if (!top || typeof top !== "object") return null;
  const plan = top.Plan ?? (top["Node Type"] ? top : null);
  if (!plan) return null;
  return {
    root: fromJsonNode(plan),
    summary: {
      planningMs: num(top["Planning Time"]),
      executionMs: num(top["Execution Time"]),
      jitFunctions: num(top.JIT?.Functions),
      jitMs: num(top.JIT?.Timing?.Total),
    },
  };
}

// --- Derived figures ------------------------------------------------------

const PARALLEL_GATHER = /^(Parallel )?Gather( Merge)?\b/;

// Inclusive wall-clock time of a node: per-loop time × loops, except under
// a Gather, where the workers' loops ran side by side — there the loops are
// shared out over the processes (workers + leader).
function annotate(node, depth, processes, list) {
  node.id = list.length;
  node.depth = depth;
  list.push(node);
  const loops = node.loops ?? 0;
  node.inclusiveMs =
    node.actualTotalMs == null ? null : node.actualTotalMs * Math.max(1, processes > 1 ? loops / processes : loops);
  const childProcesses = PARALLEL_GATHER.test(node.label) ? (node.workersLaunched ?? 0) + 1 : processes;
  for (const child of node.children) annotate(child, depth + 1, childProcesses, list);

  const childMs = node.children.reduce((sum, c) => sum + (c.inclusiveMs ?? 0), 0);
  node.selfMs = node.inclusiveMs == null ? null : Math.max(0, node.inclusiveMs - childMs);
  const childCost = node.children.reduce((sum, c) => sum + (c.totalCost ?? 0), 0);
  node.selfCost = node.totalCost == null ? null : Math.max(0, node.totalCost - childCost);
  if (node.buffers) {
    const self = { ...node.buffers };
    for (const child of node.children) {
      if (!child.buffers) continue;
      for (const key of Object.keys(self)) self[key] = Math.max(0, self[key] - child.buffers[key]);
    }
    node.selfBuffers = self;
  } else node.selfBuffers = null;
  // How far the planner's row estimate was off: ≥ 1, either direction.
  if (node.actualRows != null && node.planRows != null && !node.neverExecuted) {
    const est = Math.max(node.planRows, 1);
    const act = Math.max(node.actualRows, 1);
    node.misestimate = { factor: Math.max(est, act) / Math.min(est, act), under: act > est };
  } else node.misestimate = null;
}

export function parsePlan(source) {
  if (typeof source !== "string" || !source.trim()) return null;
  let parsed = null;
  const trimmed = source.trim();
  if (trimmed.startsWith("[") || trimmed.startsWith("{")) {
    try {
      parsed = parseJson(JSON.parse(trimmed));
    } catch {
      parsed = null;
    }
  }
  parsed = parsed ?? parseText(source);
  if (!parsed) return null;

  const nodes = [];
  annotate(parsed.root, 0, 1, nodes);
  const { root } = parsed;
  const analyzed = nodes.some((n) => n.loops != null);
  return {
    root,
    nodes,
    summary: {
      ...parsed.summary,
      analyzed,
      // EXPLAIN's root buffers already include every node below it.
      buffers: root.buffers,
      temp: root.temp,
      totalCost: root.totalCost,
      rows: analyzed ? (root.actualRows ?? 0) * Math.max(root.loops ?? 1, 1) : root.planRows,
      executionMs: parsed.summary.executionMs ?? root.inclusiveMs,
      nodeCount: nodes.length,
    },
  };
}
