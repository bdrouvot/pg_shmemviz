"use strict";

const HEX_WINDOW = 256;
const MAX_NAVIGATION_HISTORY = 100;
const NUMA_PIXEL_SAMPLE_LIMIT = 128;
const DEFAULT_OVERVIEW_PANE_HEIGHT = 152;
const DEFAULT_BYTES_PANE_HEIGHT = 272;
const OVERVIEW_PANE_STORAGE_KEY = "pg_shmemviz.overviewPaneHeight";
const BYTES_PANE_STORAGE_KEY = "pg_shmemviz.bytesPaneHeight";
const DEFAULT_SIDE_PANE_WIDTHS = { left: 244, right: 390 };
const SIDE_PANE_STORAGE_KEYS = {
  left: "pg_shmemviz.leftPaneWidth",
  right: "pg_shmemviz.rightPaneWidth",
};
const $ = (selector) => document.querySelector(selector);

// Shared state keeps the map, structure, and physical byte views synchronized.
const state = {
  snapshot: null,
  snapshotSides: {},
  comparison: null,
  comparisonByAllocation: { before: new Map(), after: new Map() },
  comparisonBySegment: { before: new Map(), after: new Map() },
  side: "after",
  allAllocations: [],
  allocations: [],
  filteredAllocations: [],
  segments: [],
  segmentId: "main",
  selectedAllocation: null,
  selectedType: "",
  selectedIndex: 0,
  detail: null,
  bufferCache: null,
  layoutDiff: null,
  byteDiff: new Map(),
  activeField: null,
  activeReference: null,
  expandedRows: new Set(),
  focusedOffset: 0,
  bytesOffset: 0,
  bytesRequest: 0,
  layoutRequest: 0,
  backHistory: [],
  forwardHistory: [],
  historyBusy: false,
  mapStart: 0,
  mapEnd: 1,
  mapMode: "allocations",
  mapSelection: null,
};

const categories = [
  "internal", "core", "buffers", "wal", "processes", "locking",
  "activity", "replication", "dynamic-memory", "io", "transactions",
  "hash", "anonymous", "unused", "padding",
];

const numaColors = [
  "#0072B2", "#D55E00", "#CC79A7", "#009E73", "#E69F00", "#6F4E9C",
];

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text === null ? "" : String(text);
  return node;
}

function formatNumber(value) {
  return new Intl.NumberFormat().format(Number(value || 0));
}

function formatBytes(value) {
  const units = ["B", "KiB", "MiB", "GiB"];
  let amount = Number(value || 0);
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index += 1;
  }
  return `${amount.toFixed(index === 0 || amount >= 10 ? 0 : 1)} ${units[index]}`;
}

function hex(value, width = 0) {
  return `0x${Number(value).toString(16).toUpperCase().padStart(width, "0")}`;
}

function currentSegment() {
  return state.segments.find((segment) => segment.id === state.segmentId);
}

function segmentSize() {
  return Number(currentSegment()?.size || 0);
}

function address(offset) {
  const base = BigInt(currentSegment().base_address);
  return `0x${(base + BigInt(offset)).toString(16).toUpperCase()}`;
}

function segmentLabel(segment) {
  if (segment.kind === "main") return "Main shared memory";
  if (segment.kind === "dsm-control") {
    return `DSM control (${segment.handle})`;
  }
  const kind = segment.is_dsa ? "DSA" : "DSM";
  const registered = segment.registry_name
    ? ` (${segment.registry_name})`
    : "";
  return `${kind} ${segment.handle ?? segment.id}${registered}`;
}

function categoryColor(category) {
  return getComputedStyle(document.documentElement)
    .getPropertyValue(`--${category}`)
    .trim() || "#65706a";
}

function numaColor(node) {
  return numaColors[Math.abs(Number(node)) % numaColors.length];
}

function numaScope() {
  return state.snapshot?.numa?.scope || "pgproc";
}

function numaScopeLabel(scope = numaScope()) {
  switch (scope) {
    case "none": return "disabled";
    case "buffers": return "shared buffers";
    case "all": return "all named main shmem";
    default: return "PGPROC";
  }
}

function numaSummaryLabel(scope = numaScope()) {
  switch (scope) {
    case "buffers": return "buffer NUMA nodes";
    case "all": return "shmem NUMA nodes";
    default: return "PGPROC NUMA nodes";
  }
}

function numaNodes() {
  const metadata = state.snapshot?.numa;
  if (!metadata?.captured) return [];
  if (Array.isArray(metadata.observed_nodes)) {
    return metadata.observed_nodes
      .map(Number)
      .sort((left, right) => left - right);
  }
  const result = new Set();
  metadata.ranges.forEach((range) => {
    range.nodes.forEach((node) => {
      if (node !== null && node !== undefined) result.add(Number(node));
    });
  });
  return [...result].sort((left, right) => left - right);
}

function numaNodeInRange(range, offset, pageSize) {
  const index = Math.floor((offset - Number(range.page_offset)) / pageSize);
  return index >= 0 && index < range.nodes.length
    ? range.nodes[index]
    : null;
}

function hasMultipleNumaNodes() {
  return Boolean(
    state.snapshot?.numa?.captured && Number(state.snapshot.numa.max_node) > 0
  );
}

function numaRanges(segmentId = state.segmentId) {
  if (!state.snapshot?.numa?.captured) return [];
  return state.snapshot.numa.ranges.filter(
    (range) => (range.segment || "main") === segmentId
  );
}

function hasNumaMap(segmentId = state.segmentId) {
  return Boolean(
    hasMultipleNumaNodes() && numaRanges(segmentId).length
  );
}

function numaPlacementLabel(placement, compact = false) {
  if (!placement) return "";
  const nodes = placement.nodes || [];
  if (compact) {
    const labels = nodes.map((item) => `N${item.node}`);
    if (placement.unknown_bytes) labels.push("?");
    return labels.join("+") || "?";
  }
  const total = Number(placement.covered_bytes || 0);
  const labels = nodes.map((item) => {
    const percent = total ? Math.round(Number(item.bytes) * 100 / total) : 0;
    return `node ${item.node}: ${percent}%`;
  });
  if (placement.unknown_bytes) {
    const percent = total
      ? Math.round(Number(placement.unknown_bytes) * 100 / total)
      : 0;
    labels.push(`unknown: ${percent}%`);
  }
  return labels.join(", ") || "unknown";
}

function numaNodeAt(offset, segmentId = state.segmentId) {
  const metadata = state.snapshot?.numa;
  if (!metadata?.captured) return undefined;
  const pageSize = Number(metadata.page_size);
  for (const range of metadata.ranges) {
    if ((range.segment || "main") !== segmentId) continue;
    const start = Number(range.offset);
    const end = start + Number(range.size);
    if (offset < start || offset >= end) continue;
    return numaNodeInRange(range, offset, pageSize);
  }
  return undefined;
}

function numaNodeCounts(range, start, end, pageSize) {
  const pageOffset = Number(range.page_offset);
  const first = Math.max(
    0,
    Math.floor((start - pageOffset) / pageSize)
  );
  const last = Math.min(
    range.nodes.length,
    Math.ceil((end - pageOffset) / pageSize)
  );
  const pageCount = last - first;
  const counts = new Map();
  if (pageCount <= 0) return counts;

  const addPage = (index) => {
    const node = range.nodes[index] ?? null;
    counts.set(node, (counts.get(node) || 0) + 1);
  };
  if (pageCount <= NUMA_PIXEL_SAMPLE_LIMIT) {
    for (let index = first; index < last; index += 1) addPage(index);
    return counts;
  }

  // Sample large spans evenly so work for one canvas pixel stays bounded.
  const bins = 32;
  const runLength = NUMA_PIXEL_SAMPLE_LIMIT / bins;
  const selected = new Set();
  for (let bin = 0; bin < bins; bin += 1) {
    const center = first + Math.floor((bin + 0.5) * pageCount / bins);
    const runStart = Math.max(
      first,
      Math.min(last - runLength, center - Math.floor(runLength / 2))
    );
    for (let index = runStart; index < runStart + runLength; index += 1) {
      selected.add(index);
    }
  }
  selected.forEach(addPage);
  const weight = pageCount / selected.size;
  counts.forEach((count, node) => {
    counts.set(node, count * weight);
  });
  return counts;
}

function drawNumaPixel(context, pixel, height, counts) {
  const entries = [...counts.entries()].sort(([left], [right]) => {
    if (left === null) return 1;
    if (right === null) return -1;
    return Number(left) - Number(right);
  });
  const total = entries.reduce((sum, entry) => sum + entry[1], 0);
  let consumed = 0;
  let top = 0;
  entries.forEach(([node, count], index) => {
    consumed += count;
    const bottom = index === entries.length - 1
      ? height
      : Math.round(consumed / total * height);
    if (bottom <= top) return;
    context.fillStyle = node === null ? "#7B8480" : numaColor(node);
    context.fillRect(pixel, top, 1, bottom - top);
    top = bottom;
  });
}

function drawNumaMap(context, start, end, width, height) {
  const metadata = state.snapshot?.numa;
  if (!metadata?.captured) return;
  const pageSize = Number(metadata.page_size);
  const viewSize = end - start;
  const pixelLimit = Math.ceil(width);
  const pixelCounts = Array.from(
    { length: pixelLimit }, () => new Map()
  );
  context.fillStyle = "#DDE2DF";
  context.fillRect(0, 0, width, height);
  numaRanges().forEach((range) => {
    const rangeStart = Math.max(start, Number(range.offset));
    const rangeEnd = Math.min(
      end, Number(range.offset) + Number(range.size)
    );
    if (rangeEnd <= rangeStart) return;

    const firstPixel = Math.max(
      0, Math.floor((rangeStart - start) / viewSize * width)
    );
    const lastPixel = Math.min(
      pixelLimit, Math.ceil((rangeEnd - start) / viewSize * width)
    );
    for (let pixel = firstPixel; pixel < lastPixel; pixel += 1) {
      const pixelStart = start + pixel / width * viewSize;
      const pixelEnd = start + (pixel + 1) / width * viewSize;
      const overlapStart = Math.max(rangeStart, pixelStart);
      const overlapEnd = Math.min(rangeEnd, pixelEnd);
      const counts = numaNodeCounts(
        range, overlapStart, overlapEnd, pageSize
      );
      counts.forEach((count, node) => {
        const combined = pixelCounts[pixel];
        combined.set(node, (combined.get(node) || 0) + count);
      });
    }
  });
  pixelCounts.forEach((counts, pixel) => {
    if (counts.size) drawNumaPixel(context, pixel, height, counts);
  });
}

function addDetail(list, label, value) {
  list.append(element("dt", "", label), element("dd", "", value));
}

function isComparison() {
  return Boolean(state.comparison);
}

function comparisonPair(allocation = state.selectedAllocation) {
  if (!allocation || !isComparison()) return null;
  return state.comparisonByAllocation[state.side].get(allocation.id) || null;
}

function segmentComparison(segmentId = state.segmentId) {
  if (!isComparison()) return null;
  return state.comparisonBySegment[state.side].get(segmentId) || null;
}

function comparisonLabel(pair) {
  if (!pair) return "";
  return pair.status === "changed" && pair.changes.length
    ? pair.changes.join(", ")
    : pair.status;
}

function diffBadge(pair) {
  const badge = element("span", `diff-badge ${pair.status}`);
  badge.textContent = comparisonLabel(pair);
  return badge;
}

function setupComparisonMaps() {
  if (!isComparison()) return;
  state.comparison.allocations.forEach((pair) => {
    ["before", "after"].forEach((side) => {
      if (pair[side]) {
        state.comparisonByAllocation[side].set(pair[side].id, pair);
      }
    });
  });
  state.comparison.segments.forEach((pair) => {
    ["before", "after"].forEach((side) => {
      if (pair[side]) {
        state.comparisonBySegment[side].set(pair[side].id, pair);
      }
    });
  });
}

// History stores semantic selection together with the physical byte offset.
function captureLocation() {
  if (!state.snapshot || !currentSegment()) return null;
  const maximum = Math.max(0, segmentSize() - 1);
  return {
    side: state.side,
    segmentId: state.segmentId,
    allocationId: state.selectedAllocation?.id ?? null,
    typeName: state.selectedType,
    index: state.selectedIndex,
    offset: Math.max(0, Math.min(maximum, state.focusedOffset)),
    activeFieldPath: state.activeField?.path ?? null,
    activeReferencePath: state.activeReference?.path ?? null,
    referencesOpen: $("#reference-section")?.open || false,
    expandedRows: [...state.expandedRows],
  };
}

function sameLocation(left, right) {
  return Boolean(left && right)
    && left.side === right.side
    && left.segmentId === right.segmentId
    && left.allocationId === right.allocationId
    && left.typeName === right.typeName
    && left.index === right.index
    && left.offset === right.offset
    && left.activeFieldPath === right.activeFieldPath
    && left.activeReferencePath === right.activeReferencePath;
}

function locationLabel(location) {
  const allocation = state.allAllocations.find((item) => (
    item.id === location.allocationId
    && item.segment === location.segmentId
  ));
  if (allocation) return allocation.name;
  const segment = state.segments.find((item) => item.id === location.segmentId);
  return segment ? `${segmentLabel(segment)} ${hex(location.offset)}` : "location";
}

function updateHistoryControls() {
  const back = $("#history-back");
  const forward = $("#history-forward");
  if (!back || !forward) return;
  const previous = state.backHistory[state.backHistory.length - 1];
  const next = state.forwardHistory[state.forwardHistory.length - 1];
  back.disabled = state.historyBusy || !previous;
  forward.disabled = state.historyBusy || !next;
  back.title = previous
    ? `Back to ${locationLabel(previous)}`
    : "No previous location";
  forward.title = next
    ? `Forward to ${locationLabel(next)}`
    : "No next location";
}

function rowByPath(path) {
  if (!path || !state.detail) return null;
  return flattenLayoutRows(state.detail.rows).find((row) => row.path === path)
    || null;
}

function referenceByPath(path) {
  if (!path || !state.detail) return null;
  return (state.detail.references || []).find(
    (reference) => reference.path === path
  ) || null;
}

async function restoreLocation(location) {
  if (location.side && location.side !== state.side) {
    await switchSnapshotSide(location.side, false);
  }
  const maximum = Math.max(0, Number(
    state.segments.find((item) => item.id === location.segmentId)?.size || 1
  ) - 1);
  const offset = Math.max(0, Math.min(maximum, location.offset));
  await setSegment(location.segmentId, offset);

  const allocation = state.allAllocations.find((item) => (
    item.id === location.allocationId
    && item.segment === location.segmentId
  ));
  if (
    allocation
    && state.selectedAllocation?.id !== allocation.id
  ) {
    await selectAllocation(allocation, offset);
  }

  if (allocation?.off === null) return;
  if (location.typeName) {
    await loadLayout(location.typeName, location.index);
  } else if (state.selectedType) {
    state.selectedType = "";
    $("#type-select").value = "";
    clearLayout("Select a structure type to interpret this allocation.");
  }

  if (state.detail) {
    state.expandedRows = new Set(location.expandedRows);
    state.activeField = rowByPath(location.activeFieldPath);
    state.activeReference = referenceByPath(location.activeReferencePath);
    if (state.activeReference && !state.activeField) {
      state.activeField = rowByPath(state.activeReference.source_path);
    }
    $("#reference-section").open = Boolean(location.referencesOpen);
    renderLayout();
  }
  await loadBytes(offset);
}

async function navigate(action) {
  if (state.historyBusy) return;
  const source = captureLocation();
  state.historyBusy = true;
  updateHistoryControls();
  try {
    await action();
    const destination = captureLocation();
    if (!source || !destination || sameLocation(source, destination)) return;
    const previous = state.backHistory[state.backHistory.length - 1];
    if (!sameLocation(previous, source)) {
      state.backHistory.push(source);
      if (state.backHistory.length > MAX_NAVIGATION_HISTORY) {
        state.backHistory.shift();
      }
    }
    state.forwardHistory = [];
  } finally {
    state.historyBusy = false;
    updateHistoryControls();
  }
}

async function navigateHistory(direction) {
  if (state.historyBusy) return;
  const sourceStack = direction < 0
    ? state.backHistory
    : state.forwardHistory;
  const destinationStack = direction < 0
    ? state.forwardHistory
    : state.backHistory;
  const target = sourceStack.pop();
  if (!target) return;

  const current = captureLocation();
  state.historyBusy = true;
  updateHistoryControls();
  try {
    await restoreLocation(target);
    if (current) destinationStack.push(current);
  } catch (error) {
    sourceStack.push(target);
    throw error;
  } finally {
    state.historyBusy = false;
    updateHistoryControls();
  }
}

function renderHeader() {
  const metadata = state.snapshot;
  const snapshot = metadata.snapshot;
  const sideName = isComparison()
    ? state.comparison[state.side].name
    : "";
  $("#server-version").textContent = isComparison()
    ? `${snapshot.server_version} | ${state.side}`
    : snapshot.server_version;
  $("#capture-time").textContent = isComparison()
    ? `${sideName} | captured ${metadata.created_at}`
    : `captured ${metadata.created_at}`;
  $("#mode-badge").textContent = isComparison()
    ? "Snapshot comparison"
    : "Offline snapshot";
  $("#comparison-controls").hidden = !isComparison();
  document.querySelectorAll("[data-snapshot-side]").forEach((button) => {
    button.classList.toggle("active", button.dataset.snapshotSide === state.side);
    button.setAttribute(
      "aria-pressed",
      String(button.dataset.snapshotSide === state.side)
    );
  });

  const values = [
    [formatBytes(snapshot.size), "main shmem"],
    [formatNumber(metadata.segments.length), "segments"],
    [formatNumber(metadata.summary.allocation_count), "allocations"],
    [formatNumber(metadata.summary.typed_allocations), "typed"],
    [formatBytes(metadata.summary.allocator_padding_bytes), "allocator padding"],
  ];
  const nodes = numaNodes();
  const bufferSummary = metadata.buffercache?.summary;
  if (bufferSummary) {
    values.push([formatNumber(bufferSummary.buffers_used), "buffers used"]);
  }
  if (hasMultipleNumaNodes()) {
    values.push([formatNumber(nodes.length), numaSummaryLabel()]);
  }
  const summary = $("#global-summary");
  summary.replaceChildren();
  values.forEach(([value, label]) => {
    const item = element("span", "summary-value");
    item.append(element("strong", "", value), element("span", "", label));
    summary.append(item);
  });

  const details = $("#snapshot-details");
  details.replaceChildren();
  addDetail(details, "Server", snapshot.server_version);
  addDetail(details, "Byte order", snapshot.byte_order);
  addDetail(details, "Pointer size", `${snapshot.pointer_size} B`);
  addDetail(details, "Base address", snapshot.base_address);
  addDetail(details, "Creator PID", snapshot.creator_pid);
  addDetail(details, "Capture PID", snapshot.capture_pid);
  addDetail(details, "Segments", formatNumber(metadata.segments.length));
  addDetail(details, "DSM bytes", formatBytes(metadata.summary.dsm_bytes));
  addDetail(
    details,
    "pgstats entries",
    formatNumber(metadata.summary.pgstats_entries)
  );
  addDetail(
    details,
    "DSM registry entries",
    formatNumber(metadata.summary.dsm_registry_entries || 0)
  );
  if (metadata.numa?.captured) {
    if (hasMultipleNumaNodes()) {
      addDetail(details, "NUMA scope", numaScopeLabel());
      addDetail(details, "Observed node IDs", nodes.join(", "));
      addDetail(details, "NUMA page", formatBytes(metadata.numa.page_size));
      addDetail(
        details, "Captured ranges", formatNumber(metadata.numa.ranges.length)
      );
    } else {
      addDetail(
        details, "NUMA",
        `single-node system (node 0); scope: ${numaScopeLabel()}`
      );
    }
  } else if (metadata.numa) {
    const scope = numaScope();
    if (scope === "none") {
      addDetail(details, "NUMA", "disabled");
    } else {
      const status = metadata.numa.available ? "query failed" : "unavailable";
      addDetail(details, "NUMA", `${status}; scope: ${numaScopeLabel()}`);
    }
  }
  addDetail(details, "Named bytes", formatBytes(metadata.summary.named_bytes));
  addDetail(details, "Unused", formatBytes(metadata.summary.unused_bytes));

  const bufferSection = $("#buffercache-summary-section");
  const bufferDetails = $("#buffercache-summary");
  const bufferCache = metadata.buffercache;
  bufferSection.hidden = !bufferCache?.installed;
  bufferDetails.replaceChildren();
  if (bufferCache?.installed) {
    addDetail(bufferDetails, "Version", bufferCache.version);
    addDetail(
      bufferDetails,
      "Full details",
      bufferCache.details_captured ? "captured" : "not captured"
    );
    if (bufferCache.summary) {
      addDetail(
        bufferDetails, "Used",
        formatNumber(bufferCache.summary.buffers_used)
      );
      addDetail(
        bufferDetails, "Unused",
        formatNumber(bufferCache.summary.buffers_unused)
      );
      addDetail(
        bufferDetails, "Dirty",
        formatNumber(bufferCache.summary.buffers_dirty)
      );
      addDetail(
        bufferDetails, "Pinned",
        formatNumber(bufferCache.summary.buffers_pinned)
      );
      addDetail(
        bufferDetails, "Usage average",
        bufferCache.summary.usagecount_avg == null
          ? "-"
          : Number(bufferCache.summary.usagecount_avg).toFixed(2)
      );
    }
    (bufferCache.usage_counts || []).forEach((item) => {
      addDetail(
        bufferDetails,
        `Usage ${item.usage_count}`,
        `${formatNumber(item.buffers)} buffers, ${
          formatNumber(item.dirty)} dirty, ${formatNumber(item.pinned)} pinned`
      );
    });
  }

  const comparisonSection = $("#comparison-section");
  const changeFilter = $("#change-filter-wrap");
  comparisonSection.hidden = !isComparison();
  changeFilter.hidden = !isComparison();
  if (isComparison()) {
    const counts = state.comparison.summary.allocations;
    const comparisonSummary = $("#comparison-summary");
    comparisonSummary.replaceChildren();
    ["changed", "added", "removed", "unchanged"].forEach((status) => {
      const item = element("span", `summary-${status}`);
      item.append(
        element("span", "", status),
        element("strong", "", formatNumber(counts[status] || 0))
      );
      comparisonSummary.append(item);
    });
  }
}

function renderMapLegend() {
  const legend = $("#category-legend");
  legend.replaceChildren();
  if (state.mapMode === "numa" && hasNumaMap()) {
    numaNodes().forEach((node) => {
      const item = element("span", "legend-item numa-legend");
      const swatch = element("i", "category-dot");
      swatch.style.setProperty("--category-color", numaColor(node));
      item.append(swatch, element("span", "", `NUMA node ${node}`));
      legend.append(item);
    });
    const outside = element("span", "legend-item numa-legend");
    const swatch = element("i", "category-dot");
    swatch.style.setProperty("--category-color", "#DDE2DF");
    outside.append(
      swatch,
      element("span", "", "outside captured scope")
    );
    legend.append(outside);
    return;
  }

  const present = new Set(state.allAllocations.map((item) => item.category));
  categories.filter(
    (category) => present.has(category) || category === "padding"
  ).forEach((category) => {
    const item = element("span", "legend-item");
    const swatch = element("i", "category-dot");
    swatch.style.setProperty("--category-color", categoryColor(category));
    item.append(swatch, element("span", "", category.replaceAll("-", " ")));
    legend.append(item);
  });
}

function renderMapModeControls() {
  const available = hasNumaMap();
  if (!available) state.mapMode = "allocations";
  const overview = $("#memory-overview");
  const availabilityChanged = overview.classList.contains("has-map-tabs")
    !== available;
  const tabs = $("#map-mode-tabs");
  tabs.hidden = !available;
  overview.classList.toggle("has-map-tabs", available);
  document.querySelectorAll("[data-map-mode]").forEach((button) => {
    const active = button.dataset.mapMode === state.mapMode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
  });
  const canvas = $("#memory-map");
  const tab = state.mapMode === "numa"
    ? $("#map-tab-numa")
    : $("#map-tab-allocations");
  canvas.setAttribute("aria-labelledby", tab.id);
  canvas.setAttribute(
    "aria-label",
    state.mapMode === "numa"
      ? "Physical shared-memory NUMA placement map"
      : "Physical shared-memory allocation map"
  );
  renderMapLegend();
  if (availabilityChanged) {
    setOverviewPaneHeight(currentOverviewPaneHeight());
  }
}

function setMapMode(mode) {
  state.mapMode = mode === "numa" && hasNumaMap()
    ? "numa"
    : "allocations";
  state.mapSelection = null;
  $("#map-tooltip").hidden = true;
  renderMapModeControls();
  drawMemoryMap();
}

function populateFilters() {
  const present = [...new Set(state.allAllocations.map((item) => item.category))];
  const categorySelect = $("#category-filter");
  const previousCategory = categorySelect.value;
  categorySelect.replaceChildren();
  const allCategories = element("option", "", "All categories");
  allCategories.value = "";
  categorySelect.append(allCategories);
  present.sort().forEach((category) => {
    const option = element("option", "", category.replaceAll("-", " "));
    option.value = category;
    categorySelect.append(option);
  });
  categorySelect.value = present.includes(previousCategory)
    ? previousCategory
    : "";

  const typeSelect = $("#type-select");
  typeSelect.replaceChildren();
  const noOverlay = element("option", "", "No structure overlay");
  noOverlay.value = "";
  typeSelect.append(noOverlay);
  state.snapshot.types.forEach((type) => {
    const option = element(
      "option",
      "",
      `${type.name} (${formatBytes(type.size)})`
    );
    option.value = type.name;
    typeSelect.append(option);
  });

  const segmentSelect = $("#segment-select");
  segmentSelect.replaceChildren();
  state.segments.forEach((segment) => {
    const pair = segmentComparison(segment.id);
    const status = pair && pair.status !== "unchanged"
      ? ` | ${comparisonLabel(pair)}`
      : "";
    const option = element(
      "option",
      "",
      `${segmentLabel(segment)} | ${formatBytes(segment.size)}${status}`
    );
    option.value = segment.id;
    segmentSelect.append(option);
  });
  segmentSelect.value = state.segmentId;
  renderMapModeControls();
}

function renderSegmentHeader() {
  const segment = currentSegment();
  const start = state.mapStart;
  const end = state.mapEnd;
  $("#segment-title").textContent = segmentLabel(segment);
  $("#memory-range").textContent =
    `${segment.base_address} to ${address(segment.size)} | ${formatBytes(segment.size)}`;
  $("#map-middle").textContent = hex(
    start + Math.floor((end - start) / 2),
    8
  );
  $("#map-end").textContent = hex(end, 8);
  $(".map-scale span:first-child").textContent = hex(start, 8);
  const full = start === 0 && end === segment.size;
  $("#map-status").textContent = full
    ? "Full segment"
    : `${formatBytes(end - start)} visible`;
  $("#map-zoom-out").disabled = full;
  $("#map-zoom-full").disabled = full;
}

function currentFilter() {
  return {
    search: $("#allocation-search").value.trim().toLowerCase(),
    category: $("#category-filter").value,
    typed: $("#typed-filter").checked,
    change: isComparison() ? $("#change-filter").value : "",
  };
}

function applyFilters() {
  const filter = currentFilter();
  state.filteredAllocations = state.allocations.filter((allocation) => {
    if (filter.category && allocation.category !== filter.category) return false;
    if (filter.typed && !allocation.overlay) return false;
    const pair = comparisonPair(allocation);
    if (filter.change && pair?.status !== filter.change) return false;
    if (!filter.search) return true;
    return [
      allocation.name,
      allocation.category,
      allocation.overlay?.type || "",
      allocation.off === null ? "" : hex(allocation.off),
    ].join(" ").toLowerCase().includes(filter.search);
  });
  renderAllocationList();
}

function renderAllocationList() {
  const list = $("#allocation-list");
  list.replaceChildren();
  state.filteredAllocations.forEach((allocation) => {
    const pair = comparisonPair(allocation);
    const row = element(
      "div",
      `allocation-row${pair ? ` comparison-${pair.status}` : ""}`
    );
    row.dataset.allocationId = String(allocation.id);
    row.setAttribute("role", "option");
    const selected = allocation.id === state.selectedAllocation?.id;
    row.setAttribute("aria-selected", String(selected));
    if (selected) row.classList.add("selected");

    const name = element("span", "allocation-name");
    const dot = element("i", "category-dot");
    dot.style.setProperty("--category-color", categoryColor(allocation.category));
    name.append(dot, element("span", "", allocation.name));
    if (pair && pair.status !== "unchanged") name.append(diffBadge(pair));

    const allocated = element(
      "span",
      allocation.allocator_padding ? "mono padding-note" : "mono",
      formatBytes(allocation.allocated_size)
    );
    if (allocation.allocator_padding) {
      allocated.title = `${formatBytes(allocation.allocator_padding)} alignment padding`;
    }
    row.append(
      element(
        "span",
        "mono",
        allocation.off === null ? "-" : hex(allocation.off, 8)
      ),
      name,
      element("span", "category-label", allocation.category),
      element("span", "mono", formatBytes(allocation.size)),
      allocated,
      element("span", "mono", allocation.overlay?.type || "-")
    );
    const locationTitle = allocation.off === null
      ? `${allocation.name} has no individually tracked physical offset`
      : `${allocation.name} | ${address(allocation.off)}`;
    row.title = pair
      ? `${locationTitle} | ${comparisonLabel(pair)}`
      : locationTitle;
    row.addEventListener("click", () => {
      navigate(() => selectAllocation(allocation));
    });
    list.append(row);
  });
  $("#allocation-count").textContent =
    `${formatNumber(state.filteredAllocations.length)} of ${
      formatNumber(state.allocations.length)
    } entries`;
}

function findAllocationAt(offset) {
  const candidates = state.allocations.filter((allocation) => (
    allocation.off !== null
    && offset >= allocation.off
    && offset < allocation.off + allocation.size
  ));
  candidates.sort((left, right) => (
    Number(left.synthetic) - Number(right.synthetic)
    || left.size - right.size
  ));
  return candidates[0] || null;
}

function renderAllocationDetails(allocation) {
  const details = $("#allocation-details");
  details.replaceChildren();
  addDetail(
    details,
    "Segment",
    segmentLabel(currentSegment())
  );
  addDetail(
    details,
    "Offset",
    allocation.off === null ? "not tracked" : hex(allocation.off, 8)
  );
  addDetail(
    details,
    "Address",
    allocation.off === null ? "-" : address(allocation.off)
  );
  addDetail(details, "Requested", formatBytes(allocation.size));
  addDetail(details, "Allocated", formatBytes(allocation.allocated_size));
  addDetail(details, "Allocator pad", formatBytes(allocation.allocator_padding));
  addDetail(details, "Category", allocation.category);
  addDetail(details, "Synthetic", allocation.synthetic ? "yes" : "no");
  if (allocation.numa && hasMultipleNumaNodes()) {
    addDetail(details, "NUMA", numaPlacementLabel(allocation.numa));
    if (Number(allocation.numa.covered_bytes) < Number(allocation.size)) {
      addDetail(
        details, "NUMA coverage", formatBytes(allocation.numa.covered_bytes)
      );
    }
  }
  if (allocation.dsm_registry_name) {
    addDetail(details, "Registry name", allocation.dsm_registry_name);
    addDetail(details, "Registry type", allocation.dsm_registry_type || "-");
    addDetail(
      details,
      "Registered handle",
      allocation.dsm_registry_handle ?? "-"
    );
    if (allocation.dsm_registry_dshash_pointer) {
      addDetail(
        details,
        "dshash pointer",
        allocation.dsm_registry_dshash_pointer
      );
    }
    if (allocation.dsm_registry_tranche !== null
        && allocation.dsm_registry_tranche !== undefined) {
      addDetail(details, "LWLock tranche", allocation.dsm_registry_tranche);
    }
    if (allocation.dsm_registry_size !== null
        && allocation.dsm_registry_size !== undefined) {
      addDetail(
        details,
        "Registered size",
        formatBytes(allocation.dsm_registry_size)
      );
    }
  }
  const pair = comparisonPair(allocation);
  if (pair) {
    addDetail(details, "Comparison", comparisonLabel(pair));
    const otherSide = state.side === "after" ? "before" : "after";
    const other = pair[otherSide];
    addDetail(
      details,
      otherSide === "before" ? "Before offset" : "After offset",
      other?.off === null || other?.off === undefined ? "-" : hex(other.off, 8)
    );
    addDetail(
      details,
      otherSide === "before" ? "Before size" : "After size",
      other ? formatBytes(other.size) : "-"
    );
  }
}

function bufferForkName(value) {
  return ["main", "free space", "visibility map", "initialization"][
    Number(value)
  ] || `fork ${value}`;
}

function resolvedOidLabel(name, value) {
  return name
    ? `${name} (OID ${formatNumber(value)})`
    : formatNumber(value);
}

function renderBufferCache(detail) {
  state.bufferCache = detail;
  const section = $("#buffercache-section");
  section.hidden = !detail;
  if (!detail) return;

  $("#buffercache-slot").textContent =
    `${formatNumber(detail.bufferid)} of ${formatNumber(detail.slot_count)}`;
  const values = $("#buffercache-details");
  values.replaceChildren();
  addDetail(values, "Buffer ID", formatNumber(detail.bufferid));
  if (!detail.details_captured) {
    addDetail(values, "Details", "not captured");
  } else if (detail.unused) {
    addDetail(values, "State", "unused");
  } else {
    addDetail(
      values, "Database",
      resolvedOidLabel(detail.database_name, detail.reldatabase)
    );
    addDetail(
      values, "Tablespace",
      resolvedOidLabel(detail.tablespace_name, detail.reltablespace)
    );
    if (detail.relation_name) {
      addDetail(values, "Relation", detail.relation_name);
    }
    addDetail(values, "Relation file", formatNumber(detail.relfilenode));
    addDetail(values, "Fork", bufferForkName(detail.relforknumber));
    addDetail(values, "Block", formatNumber(detail.relblocknumber));
    addDetail(values, "Dirty", detail.isdirty ? "yes" : "no");
    addDetail(values, "Usage count", formatNumber(detail.usagecount));
    addDetail(
      values, "Pinning backends", formatNumber(detail.pinning_backends)
    );
  }
  if (detail.numa) {
    addDetail(values, "NUMA", numaPlacementLabel(detail.numa));
  }
  $("#open-buffer-descriptor").disabled =
    detail.descriptor_offset === undefined;
  $("#open-buffer-page").disabled = detail.block_offset === undefined;
}

// Resolve details only for the buffer slot currently visible in the inspector.
async function fetchBufferCache(offset) {
  const allocation = state.selectedAllocation;
  if (
    !state.snapshot.buffercache?.installed
    || !["Buffer Descriptors", "Buffer Blocks"].includes(allocation?.name)
  ) {
    return null;
  }
  const query = new URLSearchParams({
    allocation: String(allocation.id),
    offset: String(offset),
    snapshot: state.side,
  });
  const response = await fetch(
    `/api/buffercache?${query}`, { cache: "no-store" }
  );
  return response.ok ? response.json() : null;
}

async function selectAllocation(allocation, preferredOffset = null) {
  state.selectedAllocation = allocation;
  renderBufferCache(null);
  state.focusedOffset = preferredOffset ?? allocation.off ?? 0;
  const overlay = allocation.overlay;
  const preferredIndex = (
    preferredOffset !== null
    && overlay?.stride
    && overlay?.count
  )
    ? Math.floor((preferredOffset - allocation.off) / overlay.stride)
    : 0;
  state.selectedIndex = Math.max(
    0,
    Math.min((overlay?.count || 1) - 1, preferredIndex)
  );
  state.activeField = null;
  state.activeReference = null;
  state.expandedRows = new Set();
  state.selectedType = allocation.overlay?.type || "";
  $("#selection-name").textContent = allocation.name;
  $("#selection-range").textContent = allocation.off === null
    ? "No physical offset is available"
    : `${hex(allocation.off, 8)} to ${
      hex(allocation.off + allocation.size, 8)
    }`;
  $("#type-select").value = state.selectedType;
  const pair = comparisonPair(allocation);
  const selectionChange = $("#selection-change");
  selectionChange.hidden = !pair || pair.status === "unchanged";
  selectionChange.className = `diff-badge ${pair?.status || ""}`;
  selectionChange.textContent = pair ? comparisonLabel(pair) : "";
  renderAllocationDetails(allocation);
  renderAllocationList();
  drawMemoryMap();
  const selectedRow = $(
    `.allocation-row[data-allocation-id="${allocation.id}"]`
  );
  selectedRow?.scrollIntoView({ block: "nearest" });

  if (allocation.off === null) {
    clearLayout("This aggregate has no physical starting offset.");
    return;
  }
  if (state.selectedType) {
    await loadLayout(state.selectedType, state.selectedIndex);
  } else {
    clearLayout("Select a structure type to interpret this allocation.");
    await loadBytes(preferredOffset ?? allocation.off);
  }
}

function clearLayout(message) {
  state.detail = null;
  state.layoutDiff = null;
  state.activeField = null;
  state.activeReference = null;
  state.expandedRows = new Set();
  $("#layout-size").textContent = "-";
  $("#instance-index").value = "";
  $("#instance-index").disabled = true;
  $("#instance-total").textContent = "of 0";
  $("#instance-numa").hidden = true;
  $("#instance-numa").textContent = "";
  $("#instance-numa").title = "";
  $("#instance-prev").disabled = true;
  $("#instance-next").disabled = true;
  const list = $("#field-list");
  list.replaceChildren(element("div", "empty-message", message));
  const references = $("#reference-section");
  references.hidden = true;
  references.open = false;
  $("#reference-count").textContent = "0";
  $("#reference-list").replaceChildren();
}

async function loadLayout(typeName, index = 0) {
  if (!state.selectedAllocation || !typeName) return;
  const request = ++state.layoutRequest;
  const query = new URLSearchParams({
    allocation: String(state.selectedAllocation.id),
    type: typeName,
    index: String(index),
    snapshot: state.side,
  });
  const response = await fetch(`/api/layout?${query}`, { cache: "no-store" });
  if (!response.ok) {
    const message = response.status === 400
      ? "The selected structure does not fit in this allocation."
      : `Unable to load layout (HTTP ${response.status}).`;
    if (request === state.layoutRequest) clearLayout(message);
    return;
  }
  const detail = await response.json();
  let layoutDiff = null;
  const pair = comparisonPair();
  if (pair?.before && pair?.after) {
    const diffQuery = new URLSearchParams({
      comparison: String(pair.id),
      type: typeName,
      index: String(index),
    });
    const diffResponse = await fetch(
      `/api/layout-diff?${diffQuery}`,
      { cache: "no-store" }
    );
    if (diffResponse.ok) layoutDiff = await diffResponse.json();
  }
  if (request !== state.layoutRequest) return;
  state.selectedType = typeName;
  state.selectedIndex = detail.index;
  state.detail = detail;
  state.layoutDiff = layoutDiff;
  state.activeField = null;
  state.activeReference = null;
  state.expandedRows = new Set();
  $("#reference-section").open = false;
  renderLayout();
  await loadBytes(detail.instance_offset);
}

function fieldTypeLabel(row) {
  if (row.kind === "padding" || row.kind === "element-padding") {
    return row.name;
  }
  const descriptor = row.type || {};
  if (descriptor.kind === "array") {
    const count = descriptor.count === null ? "?" : descriptor.count;
    return `${descriptor.element?.name || "value"}[${count}]`;
  }
  return descriptor.name || descriptor.layout || descriptor.kind || "-";
}

function flattenLayoutRows(rows, visibleOnly = false, result = []) {
  rows.forEach((row) => {
    result.push(row);
    if (
      row.children
      && (!visibleOnly || state.expandedRows.has(row.path))
    ) {
      flattenLayoutRows(row.children, visibleOnly, result);
    }
  });
  return result;
}

function rowAncestry(rows, target, ancestors = []) {
  for (const row of rows) {
    const path = [...ancestors, row];
    if (row === target) return path;
    if (row.children) {
      const found = rowAncestry(row.children, target, path);
      if (found) return found;
    }
  }
  return null;
}

// A collapsed child is represented by its nearest visible ancestor.
function visibleActiveField(rows, target) {
  if (!target) return null;
  const ancestry = rowAncestry(rows, target);
  if (!ancestry) return null;
  let visible = ancestry[0];
  for (let index = 1; index < ancestry.length; index += 1) {
    if (!state.expandedRows.has(ancestry[index - 1].path)) break;
    visible = ancestry[index];
  }
  return visible;
}

function referenceSegmentLabel(segmentId) {
  const segment = state.segments.find((item) => item.id === segmentId);
  if (!segment || segmentId === "main") return segmentId;
  if (segment.kind === "dsm-control") return "DSM control";
  if (segment.handle !== null && segment.handle !== undefined) {
    return `${segment.is_dsa ? "DSA" : "DSM"} ${segment.handle}`;
  }
  return segmentId;
}

function activateReference(reference) {
  state.activeReference = reference;
  state.activeField = rowByPath(reference.source_path);
  renderLayout();
}

function renderReferences() {
  const section = $("#reference-section");
  const references = state.detail?.references || [];
  section.hidden = references.length === 0;
  $("#reference-count").textContent = formatNumber(references.length);
  const list = $("#reference-list");
  list.replaceChildren();
  if (!references.length) {
    section.open = false;
    return;
  }

  references.forEach((reference) => {
    const item = element("button", "reference-row");
    item.type = "button";
    if (state.activeReference === reference) {
      item.classList.add("active");
      item.setAttribute("aria-current", "true");
    }

    const location = element("span", "reference-location mono");
    location.append(
      element("strong", "", referenceSegmentLabel(reference.segment)),
      element("small", "", hex(reference.offset, 8))
    );
    const identity = element("span", "reference-identity");
    identity.append(
      element("strong", "", reference.name),
      element(
        "small",
        "",
        `${reference.type || "bytes"} via ${reference.source_path}`
      )
    );
    const size = element("span", "mono", formatBytes(reference.size));
    const numa = element("span", "reference-numa");
    if (reference.numa && hasMultipleNumaNodes()) {
      const badge = element(
        "small", "numa-badge", numaPlacementLabel(reference.numa, true)
      );
      badge.title = `NUMA placement: ${
        numaPlacementLabel(reference.numa)
      }`;
      if (reference.numa.nodes?.length === 1) {
        badge.style.setProperty(
          "--numa-color", numaColor(reference.numa.nodes[0].node)
        );
      }
      numa.append(badge);
    } else {
      numa.textContent = "-";
    }
    item.title = [
      reference.name,
      `Source field: ${reference.source_path}`,
      `Exact bound: ${reference.basis}`,
    ].join("\n");
    item.append(location, identity, size, numa);
    item.addEventListener("click", () => {
      if (reference.segment !== state.segmentId) {
        activateReference(reference);
        navigate(() => selectOffset(reference.offset, reference.segment));
        return;
      }
      navigate(async () => {
        activateReference(reference);
        await loadBytes(reference.offset);
      });
    });
    list.append(item);
  });
}

function renderLayout() {
  const detail = state.detail;
  if (!detail) return;
  const layoutSize = $("#layout-size");
  const allocationSize = Number(detail.allocation_size || detail.type_size);
  layoutSize.textContent = allocationSize === Number(detail.type_size)
    ? formatBytes(detail.type_size)
    : `${formatBytes(detail.type_size)} of ${formatBytes(allocationSize)}`;
  layoutSize.title = [
    `Inline structure: ${formatBytes(detail.type_size)}`,
    `Instance stride: ${formatBytes(detail.stride)}`,
    `Parent allocation: ${formatBytes(allocationSize)}`,
  ].join("\n");
  const input = $("#instance-index");
  input.disabled = false;
  input.value = String(detail.index);
  input.max = String(detail.count - 1);
  $("#instance-total").textContent = `of ${formatNumber(detail.count)}`;
  const instanceNuma = $("#instance-numa");
  instanceNuma.hidden = !detail.numa || !hasMultipleNumaNodes();
  instanceNuma.textContent = numaPlacementLabel(detail.numa, true);
  instanceNuma.title = detail.numa
    ? `NUMA placement: ${numaPlacementLabel(detail.numa)}`
    : "";
  $("#instance-prev").disabled = detail.index <= 0;
  $("#instance-next").disabled = detail.index >= detail.count - 1;

  const list = $("#field-list");
  list.replaceChildren();
  const rows = flattenLayoutRows(detail.rows, true);
  const visibleTarget = visibleActiveField(detail.rows, state.activeField);
  let activeItem = null;
  rows.forEach((row, rowIndex) => {
    const rowDiff = state.layoutDiff?.rows?.[row.path];
    const item = element("div", `field-row ${row.kind}`);
    if (rowDiff && rowDiff.status !== "unchanged") {
      item.classList.add(`diff-${rowDiff.status}`);
      item.title = rowDiff.before !== null || rowDiff.after !== null
        ? `Before: ${rowDiff.before ?? "-"}\nAfter: ${rowDiff.after ?? "-"}`
        : `Comparison: ${rowDiff.status}`;
    }
    item.dataset.rowIndex = String(rowIndex);
    item.style.setProperty("--field-depth", String(row.depth || 0));
    const identity = element("span", "field-identity");
    const expandable = Boolean(row.children?.length);
    const expanded = expandable && state.expandedRows.has(row.path);
    const toggle = expandable
      ? element("button", "field-toggle", expanded ? "-" : "+")
      : element("i", "field-toggle-spacer");
    if (expandable) {
      toggle.type = "button";
      toggle.title = expanded ? "Collapse nested fields" : "Expand nested fields";
      toggle.setAttribute("aria-label", toggle.title);
      toggle.setAttribute("aria-expanded", String(expanded));
      toggle.addEventListener("click", (event) => {
        event.stopPropagation();
        if (expanded) state.expandedRows.delete(row.path);
        else state.expandedRows.add(row.path);
        renderLayout();
      });
    }
    const copy = element("span", "field-copy");
    copy.append(
      element("strong", "", row.name),
      element("small", "", fieldTypeLabel(row))
    );
    identity.append(toggle, copy);
    if (row.numa && hasMultipleNumaNodes()) {
      const badge = element(
        "small", "numa-badge", numaPlacementLabel(row.numa, true)
      );
      badge.title = `NUMA placement: ${numaPlacementLabel(row.numa)}`;
      if (row.numa.nodes?.length === 1) {
        badge.style.setProperty("--numa-color", numaColor(row.numa.nodes[0].node));
      }
      identity.append(badge);
    }
    const valueCell = element("span", "mono");
    if (row.value?.target_offset !== undefined) {
      const link = element("button", "pointer-link", row.value.display);
      link.type = "button";
      link.title = row.value.target_allocation_name
        ? `Open ${row.value.target_allocation_name}`
        : `Open shared-memory offset ${hex(row.value.target_offset)}`;
      link.addEventListener("click", (event) => {
        event.stopPropagation();
        state.activeField = row;
        state.activeReference = null;
        state.focusedOffset = row.absolute_offset;
        renderLayout();
        navigate(() => selectOffset(
          row.value.target_offset,
          row.value.target_segment || state.segmentId
        ));
      });
      valueCell.append(link);
    } else {
      valueCell.textContent = row.value?.display || "-";
    }
    if (row.children_truncated) {
      valueCell.title =
        `${formatNumber(row.children_truncated)} additional elements hidden`;
    }
    item.append(
      element("span", "mono", `+${hex(row.offset)}`),
      identity,
      element("span", "mono", formatBytes(row.size)),
      valueCell
    );
    item.addEventListener("click", () => {
      const preserveTarget = (
        row === visibleTarget && row !== state.activeField
      );
      if (expandable) {
        if (state.expandedRows.has(row.path)) {
          state.expandedRows.delete(row.path);
        } else {
          state.expandedRows.add(row.path);
        }
      }
      if (!preserveTarget) state.activeField = row;
      state.activeReference = null;
      renderLayout();
      loadBytes(state.activeField.absolute_offset);
    });
    if (visibleTarget === row) {
      item.classList.add("active");
      item.setAttribute("aria-current", "true");
      activeItem = item;
    }
    list.append(item);
  });
  renderReferences();
  activeItem?.scrollIntoView({ block: "nearest" });
}

function rowAtOffset(offset) {
  if (!state.detail) return null;
  const directRows = flattenLayoutRows(state.detail.rows).filter((row) => (
    offset >= row.absolute_offset
    && offset < row.absolute_offset + row.size
  ));
  directRows.sort((left, right) => (
    (right.depth || 0) - (left.depth || 0)
    || Number(right.kind === "field") - Number(left.kind === "field")
  ));
  if (directRows.length) return directRows[0];

  const references = (state.detail.references || []).filter((reference) => (
    reference.segment === state.segmentId
    && offset >= reference.offset
    && offset < reference.offset + reference.size
  ));
  references.sort((left, right) => left.size - right.size);
  return references[0] || null;
}

// Allocation relative offsets keep comparisons valid when an object moves.
async function loadByteDiff(aligned, length) {
  const pair = comparisonPair();
  const allocation = state.selectedAllocation;
  if (
    !pair?.before
    || !pair?.after
    || allocation?.off === null
    || allocation?.off === undefined
  ) {
    return new Map();
  }
  const start = Math.max(aligned, allocation.off);
  const end = Math.min(
    aligned + length,
    allocation.off + allocation.size,
    allocation.off + Math.min(pair.before.size, pair.after.size)
  );
  if (end <= start) return new Map();
  const relativeOffset = start - allocation.off;
  const query = new URLSearchParams({
    comparison: String(pair.id),
    offset: String(relativeOffset),
    length: String(end - start),
  });
  const response = await fetch(`/api/diff?${query}`, { cache: "no-store" });
  if (!response.ok) return new Map();
  const diff = await response.json();
  const result = new Map();
  diff.changed.forEach((index) => {
    result.set(start + index, {
      before: diff.before[index],
      after: diff.after[index],
    });
  });
  return result;
}

async function loadBytes(offset) {
  const maximum = segmentSize() - 1;
  const aligned = Math.floor(Math.max(0, Math.min(offset, maximum)) / 16) * 16;
  const length = Math.min(HEX_WINDOW, segmentSize() - aligned);
  const request = ++state.bytesRequest;
  const bufferCachePromise = fetchBufferCache(offset);
  const response = await fetch(
    `/api/memory?snapshot=${state.side}&segment=${
      encodeURIComponent(state.segmentId)
    }&offset=${aligned}&length=${length}`,
    { cache: "no-store" }
  );
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const bytes = new Uint8Array(await response.arrayBuffer());
  const byteDiff = await loadByteDiff(aligned, length);
  const bufferCache = await bufferCachePromise;
  // Ignore an older response when rapid navigation finishes out of order.
  if (request !== state.bytesRequest) return;
  state.byteDiff = byteDiff;
  state.focusedOffset = Math.max(0, Math.min(maximum, offset));
  state.bytesOffset = aligned;
  $(".bytes-scroll").scrollTop = 0;
  renderHex(bytes, aligned);
  renderBufferCache(bufferCache);
  drawMemoryMap();
}

function byteTooltip(value, offset, row, diff) {
  const allocation = findAllocationAt(offset);
  const printable = value >= 32 && value <= 126
    ? ` | ASCII ${value === 32 ? "space" : String.fromCharCode(value)}`
    : "";
  const lines = [
    `Byte: 0x${value.toString(16).toUpperCase().padStart(2, "0")} (${value})${printable}`,
    `Offset: ${hex(offset, 8)} (${formatNumber(offset)})`,
    `Address: ${address(offset)}`,
    `Allocation: ${allocation?.name || "unclassified"}`,
  ];
  const numaNode = numaNodeAt(offset);
  if (hasMultipleNumaNodes() && numaNode !== undefined) {
    lines.push(`NUMA node: ${numaNode === null ? "unknown" : numaNode}`);
  }
  if (row) {
    const label = row.kind === "field"
      ? "Field"
      : row.kind === "reference"
        ? "Referenced region"
        : "Region";
    lines.push(
      `${label}: ${row.name}`,
      `Region offset: ${hex(offset - row.absolute_offset)} of ${formatBytes(row.size)}`
    );
  }
  if (diff) {
    lines.push(
      `Before: 0x${diff.before.toString(16).toUpperCase().padStart(2, "0")}`,
      `After: 0x${diff.after.toString(16).toUpperCase().padStart(2, "0")}`
    );
  }
  return lines.join("\n");
}

function renderHex(bytes, offset) {
  const body = $("#hex-body");
  body.replaceChildren();
  for (let rowOffset = 0; rowOffset < bytes.length; rowOffset += 16) {
    const row = element("tr");
    row.append(element("td", "hex-address", hex(offset + rowOffset, 8)));
    const byteCell = element("td", "hex-bytes");
    let ascii = "";
    for (let index = 0; index < 16; index += 1) {
      if (rowOffset + index >= bytes.length) {
        byteCell.append(element("span", "hex-byte", ""));
        ascii += " ";
        continue;
      }
      const value = bytes[rowOffset + index];
      const absolute = offset + rowOffset + index;
      const layoutRow = rowAtOffset(absolute);
      const node = element(
        "span",
        `hex-byte ${layoutRow?.kind || ""}`,
        value.toString(16).padStart(2, "0")
      );
      const numaNode = numaNodeAt(absolute);
      if (hasMultipleNumaNodes() && numaNode !== undefined) {
        node.classList.add("numa-byte");
        node.style.setProperty(
          "--numa-color", numaNode === null ? "#7B8480" : numaColor(numaNode)
        );
      }
      const active = layoutRow && (
        (layoutRow.kind === "reference" && state.activeReference === layoutRow)
        || (layoutRow.kind !== "reference" && state.activeField === layoutRow)
      );
      if (active) {
        const lineStart = offset + rowOffset;
        const lineEnd = Math.min(
          lineStart + 16,
          offset + bytes.length
        );
        const visibleStart = Math.max(
          layoutRow.absolute_offset,
          lineStart
        );
        const visibleEnd = Math.min(
          layoutRow.absolute_offset + layoutRow.size,
          lineEnd
        );
        node.classList.add("active");
        if (absolute === visibleStart) node.classList.add("active-start");
        if (absolute === visibleEnd - 1) node.classList.add("active-end");
      }
      const diff = state.byteDiff.get(absolute);
      if (diff) node.classList.add("byte-changed");
      node.title = byteTooltip(value, absolute, layoutRow, diff);
      node.addEventListener("click", () => {
        if (!layoutRow) return;
        state.focusedOffset = absolute;
        if (layoutRow.kind === "reference") {
          state.activeReference = layoutRow;
          state.activeField = rowByPath(layoutRow.source_path);
          $("#reference-section").open = true;
        } else {
          state.activeReference = null;
          state.activeField = layoutRow;
        }
        renderLayout();
        renderHex(bytes, offset);
      });
      byteCell.append(node);
      ascii += value >= 32 && value <= 126 ? String.fromCharCode(value) : ".";
    }
    row.append(byteCell, element("td", "hex-ascii", ascii));
    body.append(row);
  }
  $("#offset-jump").value = hex(offset);
  const numaNode = hasMultipleNumaNodes() ? numaNodeAt(offset) : undefined;
  $("#bytes-status").textContent =
    `${hex(offset, 8)} | ${address(offset)} | ${
      findAllocationAt(offset)?.name || "unclassified"
    }${numaNode === undefined ? "" : ` | NUMA ${
      numaNode === null ? "unknown" : numaNode
    }`}`;
  $("#bytes-prev").disabled = offset <= 0;
  $("#bytes-next").disabled =
    offset + HEX_WINDOW >= segmentSize();
  updateBytesScrollControls();
}

function updateBytesScrollControls() {
  const scroller = $(".bytes-scroll");
  const maximum = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
  $("#bytes-scroll-up").disabled = scroller.scrollTop <= 0;
  $("#bytes-scroll-down").disabled = (
    maximum === 0 || scroller.scrollTop >= maximum - 1
  );
}

function scrollPhysicalBytes(direction) {
  const scroller = $(".bytes-scroll");
  const distance = Math.max(19, Math.floor(scroller.clientHeight * 0.75));
  scroller.scrollBy({ top: direction * distance, behavior: "smooth" });
}

function resizeCanvas(canvas) {
  const ratio = window.devicePixelRatio || 1;
  const width = Math.max(1, canvas.clientWidth);
  const height = Math.max(1, canvas.clientHeight);
  canvas.width = Math.floor(width * ratio);
  canvas.height = Math.floor(height * ratio);
  const context = canvas.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  return { context, width, height };
}

function drawAllocationMap(context, start, end, width, height) {
  const size = end - start;
  context.fillStyle = categoryColor("unused");
  context.fillRect(0, 0, width, height);

  state.allocations.filter((item) => item.segment_extent)
    .forEach((allocation) => {
      context.fillStyle = categoryColor(allocation.category);
      context.fillRect(0, 0, width, height);
    });

  state.allocations.filter((item) => (
    item.off !== null && !item.synthetic && item.category !== "anonymous"
  )).forEach((allocation) => {
    if (allocation.allocator_padding) {
      const padStart = Math.max(start, allocation.extent_off);
      const padEnd = Math.min(end, allocation.off);
      if (padEnd > padStart) {
        const padX = (padStart - start) / size * width;
        const padRight = (padEnd - start) / size * width;
        context.fillStyle = categoryColor("padding");
        context.fillRect(padX, 0, Math.max(1, padRight - padX), height);
      }
    }
    const allocationStart = Math.max(start, allocation.off);
    const allocationEnd = Math.min(end, allocation.off + allocation.size);
    if (allocationEnd <= allocationStart) return;
    const x = (allocationStart - start) / size * width;
    const right = (allocationEnd - start) / size * width;
    context.fillStyle = categoryColor(allocation.category);
    context.fillRect(x, 0, Math.max(1, right - x), height);
  });

  state.allocations.filter((item) => (
    item.synthetic && !item.segment_extent && item.off !== null
  ))
    .forEach((allocation) => {
      const allocationStart = Math.max(start, allocation.off);
      const allocationEnd = Math.min(end, allocation.off + allocation.size);
      if (allocationEnd <= allocationStart) return;
      const x = (allocationStart - start) / size * width;
      const right = (allocationEnd - start) / size * width;
      context.fillStyle = categoryColor("internal");
      context.fillRect(x, height - 8, Math.max(2, right - x), 8);
    });
}

function drawMemoryMap() {
  if (!state.snapshot) return;
  const canvas = $("#memory-map");
  const { context, width, height } = resizeCanvas(canvas);
  const start = state.mapStart;
  const end = state.mapEnd;
  const size = end - start;
  if (size <= 0) return;
  context.clearRect(0, 0, width, height);

  if (state.mapMode === "numa" && hasNumaMap()) {
    drawNumaMap(context, start, end, width, height);
  } else {
    drawAllocationMap(context, start, end, width, height);
  }

  if (state.selectedAllocation && state.selectedAllocation.off !== null) {
    const allocation = state.selectedAllocation;
    const allocationStart = Math.max(start, allocation.off);
    const allocationEnd = Math.min(end, allocation.off + allocation.size);
    if (allocationEnd > allocationStart) {
      const x = (allocationStart - start) / size * width;
      const right = (allocationEnd - start) / size * width;
      context.strokeStyle = "#101713";
      context.lineWidth = 2;
      context.strokeRect(
        Math.max(1, x),
        1,
        Math.max(2, right - x),
        height - 2
      );
    }
  }

  if (state.bytesOffset >= start && state.bytesOffset < end) {
    const cursor = (state.bytesOffset - start) / size * width;
    context.beginPath();
    context.moveTo(cursor, 0);
    context.lineTo(cursor, height);
    context.strokeStyle = "#ffffff";
    context.lineWidth = 3;
    context.stroke();
    context.beginPath();
    context.moveTo(cursor, 0);
    context.lineTo(cursor, height);
    context.strokeStyle = "#101713";
    context.lineWidth = 1;
    context.stroke();
  }

  if (state.mapSelection) {
    const selectionStart = Math.min(
      state.mapSelection.start,
      state.mapSelection.end
    );
    const selectionEnd = Math.max(
      state.mapSelection.start,
      state.mapSelection.end
    );
    const x = (selectionStart - start) / size * width;
    const right = (selectionEnd - start) / size * width;
    context.fillStyle = "rgba(255, 255, 255, 0.28)";
    context.fillRect(x, 0, Math.max(1, right - x), height);
    context.strokeStyle = "#101713";
    context.lineWidth = 1;
    context.strokeRect(x, 0.5, Math.max(1, right - x), height - 1);
  }
  renderSegmentHeader();
}

function mapOffset(event) {
  const rect = event.currentTarget.getBoundingClientRect();
  const ratio = Math.max(
    0,
    Math.min(1, (event.clientX - rect.left) / rect.width)
  );
  return Math.min(
    state.mapEnd - 1,
    state.mapStart + Math.floor(ratio * (state.mapEnd - state.mapStart))
  );
}

function showMapTooltip(event) {
  const offset = mapOffset(event);
  const allocation = findAllocationAt(offset);
  let lines;
  if (state.mapMode === "numa" && hasNumaMap()) {
    const node = numaNodeAt(offset);
    const placement = node === undefined
      ? "Outside captured NUMA scope"
      : node === null
        ? "NUMA node unknown"
        : `NUMA node ${node}`;
    lines = [
      placement,
      `Offset ${hex(offset, 8)}`,
      `Address ${address(offset)}`,
      allocation?.name || "No named allocation covers this byte",
    ];
  } else {
    lines = [
      allocation?.name || "Unclassified / allocator padding",
      `Offset ${hex(offset, 8)}`,
      `Address ${address(offset)}`,
      allocation
        ? `${allocation.category} | ${formatBytes(allocation.size)} requested`
        : "No named allocation covers this byte",
    ];
  }
  const tooltip = $("#map-tooltip");
  tooltip.textContent = lines.join("\n");
  tooltip.hidden = false;
  tooltip.style.left = `${Math.max(
    8,
    Math.min(window.innerWidth - 340, event.clientX + 12)
  )}px`;
  tooltip.style.top = `${Math.max(
    8,
    Math.min(window.innerHeight - 100, event.clientY + 12)
  )}px`;
}

async function selectOffset(offset, segmentId = state.segmentId) {
  if (segmentId !== state.segmentId) {
    await setSegment(segmentId, offset);
    return;
  }
  const allocation = findAllocationAt(offset);
  if (allocation) {
    await selectAllocation(allocation, offset);
    if (
      state.detail
      && offset >= state.detail.instance_offset
      && offset < state.detail.instance_offset + state.detail.stride
    ) {
      await loadBytes(offset);
    }
  } else {
    await loadBytes(offset);
  }
}

function setMapRange(start, end) {
  const maximum = segmentSize();
  const nextStart = Math.max(0, Math.min(maximum - 1, Math.floor(start)));
  const nextEnd = Math.max(
    nextStart + 1,
    Math.min(maximum, Math.ceil(end))
  );
  state.mapStart = nextStart;
  state.mapEnd = nextEnd;
  state.mapSelection = null;
  drawMemoryMap();
}

function zoomMapOut() {
  const visible = state.mapEnd - state.mapStart;
  const nextVisible = Math.min(segmentSize(), visible * 2);
  const center = state.mapStart + visible / 2;
  let start = Math.floor(center - nextVisible / 2);
  let end = start + nextVisible;
  if (start < 0) {
    end -= start;
    start = 0;
  }
  if (end > segmentSize()) {
    start -= end - segmentSize();
    end = segmentSize();
  }
  setMapRange(start, end);
}

async function setSegment(segmentId, preferredOffset = null) {
  if (!state.segments.some((segment) => segment.id === segmentId)) return;
  state.layoutRequest += 1;
  state.bytesRequest += 1;
  state.segmentId = segmentId;
  state.allocations = state.allAllocations.filter(
    (allocation) => (allocation.segment || "main") === segmentId
  );
  state.selectedAllocation = null;
  state.selectedType = "";
  state.selectedIndex = 0;
  state.detail = null;
  state.bufferCache = null;
  renderBufferCache(null);
  state.activeField = null;
  state.activeReference = null;
  state.expandedRows = new Set();
  state.focusedOffset = 0;
  state.bytesOffset = 0;
  state.mapStart = 0;
  state.mapEnd = segmentSize();
  state.mapSelection = null;
  $("#segment-select").value = segmentId;
  applyFilters();
  renderSegmentHeader();
  renderMapModeControls();
  drawMemoryMap();

  const offset = preferredOffset === null
    ? null
    : Math.max(0, Math.min(segmentSize() - 1, preferredOffset));
  const initial = offset === null
    ? (
      state.allocations.find((item) => item.name === "Shared memory header")
      || state.allocations.find((item) => item.off !== null)
    )
    : findAllocationAt(offset);
  if (initial) {
    await selectAllocation(initial, offset);
  } else {
    $("#selection-name").textContent = "-";
    $("#selection-range").textContent = "No allocation selected";
    $("#allocation-details").replaceChildren();
    $("#type-select").value = "";
    clearLayout("Select a structure type to interpret this segment.");
    await loadBytes(offset ?? 0);
  }
}

function parseJump(value) {
  const input = value.trim();
  if (!input) return { error: "Enter an offset or address" };
  let numeric;
  try {
    if (/^0x[0-9a-f]+$/i.test(input)) numeric = BigInt(input);
    else if (/^\d+$/.test(input)) numeric = BigInt(input);
    else return { error: "Use a hexadecimal or decimal value" };
  } catch (error) {
    return { error: "Value is too large" };
  }
  const base = BigInt(currentSegment().base_address);
  const size = BigInt(segmentSize());
  let offset = numeric;
  if (numeric >= base && numeric < base + size) offset = numeric - base;
  if (offset < 0n || offset >= size) {
    return { error: "Value is outside the shared-memory snapshot" };
  }
  return { offset: Number(offset) };
}

let layoutFrame = null;

function scheduleLayoutRefresh() {
  if (layoutFrame !== null) return;
  layoutFrame = requestAnimationFrame(() => {
    layoutFrame = null;
    drawMemoryMap();
  });
}

function minimumAllocationPaneHeight() {
  return window.innerWidth <= 760 ? 200 : 220;
}

function paneSeparatorHeight() {
  return $("#overview-resizer").getBoundingClientRect().height
    + $("#bytes-resizer").getBoundingClientRect().height;
}

function bytesPaneBounds() {
  const explorer = $(".explorer");
  const overviewHeight = $("#memory-overview").getBoundingClientRect().height;
  const minimum = 140;
  const maximum = Math.max(
    minimum,
    explorer.clientHeight
      - overviewHeight
      - paneSeparatorHeight()
      - minimumAllocationPaneHeight()
  );
  return { minimum: Math.min(minimum, maximum), maximum };
}

function setBytesPaneHeight(height, persist = false) {
  const bounds = bytesPaneBounds();
  const value = Math.round(
    Math.max(bounds.minimum, Math.min(bounds.maximum, height))
  );
  $(".explorer").style.setProperty("--bytes-pane-height", `${value}px`);
  const resizer = $("#bytes-resizer");
  resizer.setAttribute("aria-valuemin", String(bounds.minimum));
  resizer.setAttribute("aria-valuemax", String(bounds.maximum));
  resizer.setAttribute("aria-valuenow", String(value));
  resizer.setAttribute("aria-valuetext", `${value} pixels`);
  if (persist) {
    try {
      localStorage.setItem(BYTES_PANE_STORAGE_KEY, String(value));
    } catch (error) {
      console.debug("Unable to persist physical bytes height", error);
    }
  }
  scheduleLayoutRefresh();
  requestAnimationFrame(updateBytesScrollControls);
}

function currentBytesPaneHeight() {
  return $("#bytes-pane").getBoundingClientRect().height;
}

function defaultBytesPaneHeight() {
  return window.innerWidth <= 760 ? 270 : DEFAULT_BYTES_PANE_HEIGHT;
}

function restoreBytesPaneHeight() {
  let value = null;
  try {
    value = Number.parseInt(localStorage.getItem(BYTES_PANE_STORAGE_KEY), 10);
  } catch (error) {
    console.debug("Unable to restore physical bytes height", error);
  }
  setBytesPaneHeight(
    Number.isFinite(value) ? value : currentBytesPaneHeight()
  );
}

function overviewPaneBounds() {
  const explorer = $(".explorer");
  const bytesHeight = $("#bytes-pane").getBoundingClientRect().height;
  const hasMapTabs = $("#memory-overview").classList.contains("has-map-tabs");
  const minimum = hasMapTabs
    ? (window.innerWidth <= 760 ? 174 : 144)
    : 112;
  const maximum = Math.max(
    minimum,
    explorer.clientHeight
      - bytesHeight
      - paneSeparatorHeight()
      - minimumAllocationPaneHeight()
  );
  return { minimum: Math.min(minimum, maximum), maximum };
}

function setOverviewPaneHeight(height, persist = false) {
  const bounds = overviewPaneBounds();
  const value = Math.round(
    Math.max(bounds.minimum, Math.min(bounds.maximum, height))
  );
  $(".explorer").style.setProperty("--overview-pane-height", `${value}px`);
  const resizer = $("#overview-resizer");
  resizer.setAttribute("aria-valuemin", String(bounds.minimum));
  resizer.setAttribute("aria-valuemax", String(bounds.maximum));
  resizer.setAttribute("aria-valuenow", String(value));
  resizer.setAttribute("aria-valuetext", `${value} pixels`);
  if (persist) {
    try {
      localStorage.setItem(OVERVIEW_PANE_STORAGE_KEY, String(value));
    } catch (error) {
      console.debug("Unable to persist overview height", error);
    }
  }
  scheduleLayoutRefresh();
}

function currentOverviewPaneHeight() {
  return $("#memory-overview").getBoundingClientRect().height;
}

function defaultOverviewPaneHeight() {
  if (window.innerWidth <= 760) {
    return $("#memory-overview").classList.contains("has-map-tabs")
      ? 174
      : 148;
  }
  return DEFAULT_OVERVIEW_PANE_HEIGHT;
}

function restoreOverviewPaneHeight() {
  let value = null;
  try {
    value = Number.parseInt(
      localStorage.getItem(OVERVIEW_PANE_STORAGE_KEY),
      10
    );
  } catch (error) {
    console.debug("Unable to restore overview height", error);
  }
  setOverviewPaneHeight(
    Number.isFinite(value) ? value : currentOverviewPaneHeight()
  );
}

function setupOverviewResizer() {
  const resizer = $("#overview-resizer");
  let drag = null;

  const finishDrag = (event) => {
    if (!drag) return;
    if (event && resizer.hasPointerCapture(event.pointerId)) {
      resizer.releasePointerCapture(event.pointerId);
    }
    drag = null;
    resizer.classList.remove("active");
    document.body.classList.remove("is-resizing");
    setOverviewPaneHeight(currentOverviewPaneHeight(), true);
  };

  resizer.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startHeight: currentOverviewPaneHeight(),
    };
    resizer.setPointerCapture(event.pointerId);
    resizer.classList.add("active");
    document.body.classList.add("is-resizing");
    event.preventDefault();
  });
  resizer.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    setOverviewPaneHeight(
      drag.startHeight + event.clientY - drag.startY
    );
  });
  resizer.addEventListener("pointerup", finishDrag);
  resizer.addEventListener("pointercancel", finishDrag);
  resizer.addEventListener("dblclick", () => {
    setOverviewPaneHeight(defaultOverviewPaneHeight(), true);
  });
  resizer.addEventListener("keydown", (event) => {
    const increments = {
      ArrowDown: 24,
      ArrowUp: -24,
      PageDown: 80,
      PageUp: -80,
    };
    if (event.key in increments) {
      setOverviewPaneHeight(
        currentOverviewPaneHeight() + increments[event.key],
        true
      );
      event.preventDefault();
    } else if (event.key === "Home" || event.key === "Enter") {
      setOverviewPaneHeight(defaultOverviewPaneHeight(), true);
      event.preventDefault();
    } else if (event.key === "End") {
      setOverviewPaneHeight(overviewPaneBounds().maximum, true);
      event.preventDefault();
    }
  });
  restoreOverviewPaneHeight();
}

function setupBytesResizer() {
  const resizer = $("#bytes-resizer");
  let drag = null;

  const finishDrag = (event) => {
    if (!drag) return;
    if (event && resizer.hasPointerCapture(event.pointerId)) {
      resizer.releasePointerCapture(event.pointerId);
    }
    drag = null;
    resizer.classList.remove("active");
    document.body.classList.remove("is-resizing");
    setBytesPaneHeight(currentBytesPaneHeight(), true);
  };

  resizer.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startHeight: currentBytesPaneHeight(),
    };
    resizer.setPointerCapture(event.pointerId);
    resizer.classList.add("active");
    document.body.classList.add("is-resizing");
    event.preventDefault();
  });
  resizer.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    setBytesPaneHeight(
      drag.startHeight + drag.startY - event.clientY
    );
  });
  resizer.addEventListener("pointerup", finishDrag);
  resizer.addEventListener("pointercancel", finishDrag);
  resizer.addEventListener("dblclick", () => {
    setBytesPaneHeight(defaultBytesPaneHeight(), true);
  });
  resizer.addEventListener("keydown", (event) => {
    const increments = {
      ArrowUp: 24,
      ArrowDown: -24,
      PageUp: 80,
      PageDown: -80,
    };
    if (event.key in increments) {
      setBytesPaneHeight(
        currentBytesPaneHeight() + increments[event.key],
        true
      );
      event.preventDefault();
    } else if (event.key === "Home" || event.key === "Enter") {
      setBytesPaneHeight(defaultBytesPaneHeight(), true);
      event.preventDefault();
    } else if (event.key === "End") {
      setBytesPaneHeight(bytesPaneBounds().maximum, true);
      event.preventDefault();
    }
  });
  restoreBytesPaneHeight();
}

function sidePaneElements(side) {
  return {
    pane: side === "left" ? $("#filter-pane") : $("#inspector"),
    resizer: side === "left" ? $("#left-resizer") : $("#right-resizer"),
    property: side === "left" ? "--left-pane-width" : "--right-pane-width",
  };
}

function sidePaneBounds(side) {
  const workspace = $(".workspace");
  const left = sidePaneElements("left");
  const right = sidePaneElements("right");
  const leftVisible = getComputedStyle(left.resizer).display !== "none";
  const rightVisible = getComputedStyle(right.resizer).display !== "none";
  const handles = (leftVisible ? left.resizer.offsetWidth : 0)
    + (rightVisible ? right.resizer.offsetWidth : 0);
  const otherWidth = side === "left"
    ? (rightVisible ? right.pane.getBoundingClientRect().width : 0)
    : (leftVisible ? left.pane.getBoundingClientRect().width : 0);
  const minimumCenter = window.innerWidth <= 1250 ? 560 : 620;
  const minimum = side === "left" ? 190 : 320;
  const preferredMaximum = side === "left" ? 420 : 560;
  const available =
    workspace.clientWidth - handles - otherWidth - minimumCenter;
  const maximum = Math.max(
    minimum,
    Math.min(preferredMaximum, available)
  );
  return { minimum: Math.min(minimum, maximum), maximum };
}

function currentSidePaneWidth(side) {
  return sidePaneElements(side).pane.getBoundingClientRect().width;
}

function defaultSidePaneWidth(side) {
  if (window.innerWidth <= 1250) {
    return side === "left" ? 210 : 340;
  }
  return DEFAULT_SIDE_PANE_WIDTHS[side];
}

function setSidePaneWidth(side, width, persist = false) {
  const elements = sidePaneElements(side);
  const bounds = sidePaneBounds(side);
  const value = Math.round(
    Math.max(bounds.minimum, Math.min(bounds.maximum, width))
  );
  $(".workspace").style.setProperty(elements.property, `${value}px`);
  elements.resizer.setAttribute("aria-valuemin", String(bounds.minimum));
  elements.resizer.setAttribute("aria-valuemax", String(bounds.maximum));
  elements.resizer.setAttribute("aria-valuenow", String(value));
  elements.resizer.setAttribute("aria-valuetext", `${value} pixels`);
  if (persist) {
    try {
      localStorage.setItem(SIDE_PANE_STORAGE_KEYS[side], String(value));
    } catch (error) {
      console.debug(`Unable to persist ${side} pane width`, error);
    }
  }
  scheduleLayoutRefresh();
}

function restoreSidePaneWidth(side) {
  const elements = sidePaneElements(side);
  let value = null;
  try {
    value = Number.parseInt(
      localStorage.getItem(SIDE_PANE_STORAGE_KEYS[side]),
      10
    );
  } catch (error) {
    console.debug(`Unable to restore ${side} pane width`, error);
  }
  const restored = Number.isFinite(value)
    ? value
    : defaultSidePaneWidth(side);
  if (getComputedStyle(elements.resizer).display === "none") {
    $(".workspace").style.setProperty(elements.property, `${restored}px`);
  } else {
    setSidePaneWidth(side, restored);
  }
}

function setupColumnResizer(side) {
  const elements = sidePaneElements(side);
  const resizer = elements.resizer;
  let drag = null;

  const finishDrag = (event) => {
    if (!drag) return;
    if (event && resizer.hasPointerCapture(event.pointerId)) {
      resizer.releasePointerCapture(event.pointerId);
    }
    drag = null;
    resizer.classList.remove("active");
    document.body.classList.remove("is-column-resizing");
    setSidePaneWidth(side, currentSidePaneWidth(side), true);
  };

  resizer.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startWidth: currentSidePaneWidth(side),
    };
    resizer.setPointerCapture(event.pointerId);
    resizer.classList.add("active");
    document.body.classList.add("is-column-resizing");
    event.preventDefault();
  });
  resizer.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const movement = event.clientX - drag.startX;
    setSidePaneWidth(
      side,
      drag.startWidth + (side === "left" ? movement : -movement)
    );
  });
  resizer.addEventListener("pointerup", finishDrag);
  resizer.addEventListener("pointercancel", finishDrag);
  resizer.addEventListener("dblclick", () => {
    setSidePaneWidth(side, defaultSidePaneWidth(side), true);
  });
  resizer.addEventListener("keydown", (event) => {
    const direction = side === "left" ? 1 : -1;
    const increments = {
      ArrowRight: 24 * direction,
      ArrowLeft: -24 * direction,
      PageDown: 80 * direction,
      PageUp: -80 * direction,
    };
    if (event.key in increments) {
      setSidePaneWidth(
        side,
        currentSidePaneWidth(side) + increments[event.key],
        true
      );
      event.preventDefault();
    } else if (event.key === "Home" || event.key === "Enter") {
      setSidePaneWidth(side, defaultSidePaneWidth(side), true);
      event.preventDefault();
    } else if (event.key === "End") {
      setSidePaneWidth(side, sidePaneBounds(side).maximum, true);
      event.preventDefault();
    }
  });
}

function setupColumnResizers() {
  setupColumnResizer("left");
  setupColumnResizer("right");
  restoreSidePaneWidth("right");
  restoreSidePaneWidth("left");
}

function setupMemoryMapEvents() {
  const canvas = $("#memory-map");
  let drag = null;

  canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startOffset: mapOffset(event),
      moved: false,
    };
    canvas.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  canvas.addEventListener("pointermove", (event) => {
    showMapTooltip(event);
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (Math.abs(event.clientX - drag.startX) >= 4) drag.moved = true;
    if (drag.moved) {
      state.mapSelection = {
        start: drag.startOffset,
        end: mapOffset(event),
      };
      drawMemoryMap();
    }
  });
  const finish = (event, cancelled = false) => {
    if (!drag || drag.pointerId !== event.pointerId) return;
    const completed = drag;
    if (canvas.hasPointerCapture(event.pointerId)) {
      canvas.releasePointerCapture(event.pointerId);
    }
    drag = null;
    if (!cancelled && completed.moved && state.mapSelection) {
      const start = Math.min(
        state.mapSelection.start,
        state.mapSelection.end
      );
      const end = Math.max(
        state.mapSelection.start,
        state.mapSelection.end
      ) + 1;
      setMapRange(start, end);
    } else if (!cancelled && !completed.moved) {
      state.mapSelection = null;
      navigate(() => selectOffset(mapOffset(event)));
    } else {
      state.mapSelection = null;
      drawMemoryMap();
    }
  };
  canvas.addEventListener("pointerup", (event) => finish(event));
  canvas.addEventListener("pointercancel", (event) => finish(event, true));
  canvas.addEventListener("mouseleave", () => {
    $("#map-tooltip").hidden = true;
  });
}

function setupEvents() {
  setupBytesResizer();
  setupOverviewResizer();
  setupColumnResizers();
  $("#history-back").addEventListener("click", () => {
    navigateHistory(-1);
  });
  $("#history-forward").addEventListener("click", () => {
    navigateHistory(1);
  });
  $("#allocation-search").addEventListener("input", applyFilters);
  $("#category-filter").addEventListener("change", applyFilters);
  $("#typed-filter").addEventListener("change", applyFilters);
  $("#change-filter").addEventListener("change", async (event) => {
    if (event.target.value === "added" && state.side !== "after") {
      await navigate(() => switchSnapshotSide("after"));
    } else if (event.target.value === "removed" && state.side !== "before") {
      await navigate(() => switchSnapshotSide("before"));
    } else {
      applyFilters();
    }
  });
  document.querySelectorAll("[data-snapshot-side]").forEach((button) => {
    button.addEventListener("click", () => {
      navigate(() => switchSnapshotSide(button.dataset.snapshotSide));
    });
  });
  $("#segment-select").addEventListener("change", (event) => {
    navigate(() => setSegment(event.target.value));
  });
  const mapModeTabs = [...document.querySelectorAll("[data-map-mode]")];
  mapModeTabs.forEach((button, index) => {
    button.addEventListener("click", () => {
      setMapMode(button.dataset.mapMode);
    });
    button.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      const movement = event.key === "ArrowRight" ? 1 : -1;
      const nextIndex = (
        index + movement + mapModeTabs.length
      ) % mapModeTabs.length;
      const next = mapModeTabs[nextIndex];
      setMapMode(next.dataset.mapMode);
      next.focus();
      event.preventDefault();
    });
  });
  $("#map-zoom-out").addEventListener("click", zoomMapOut);
  $("#map-zoom-full").addEventListener("click", () => {
    setMapRange(0, segmentSize());
  });
  $("#type-select").addEventListener("change", (event) => {
    const typeName = event.target.value;
    state.selectedType = typeName;
    state.selectedIndex = 0;
    if (typeName) loadLayout(typeName, 0);
    else {
      clearLayout("Select a structure type to interpret this allocation.");
      if (state.selectedAllocation && state.selectedAllocation.off !== null) {
        loadBytes(state.selectedAllocation.off);
      }
    }
  });
  $("#instance-prev").addEventListener("click", () => {
    if (state.detail) loadLayout(state.selectedType, state.detail.index - 1);
  });
  $("#instance-next").addEventListener("click", () => {
    if (state.detail) loadLayout(state.selectedType, state.detail.index + 1);
  });
  $("#instance-index").addEventListener("change", (event) => {
    if (!state.detail) return;
    const index = Number(event.target.value);
    if (Number.isInteger(index) && index >= 0 && index < state.detail.count) {
      loadLayout(state.selectedType, index);
    } else {
      event.target.value = String(state.detail.index);
    }
  });
  $("#bytes-prev").addEventListener("click", () => {
    navigate(() => selectOffset(
      Math.max(0, state.bytesOffset - HEX_WINDOW)
    ));
  });
  $("#bytes-next").addEventListener("click", () => {
    navigate(() => selectOffset(Math.min(
      segmentSize() - 1,
      state.bytesOffset + HEX_WINDOW
    )));
  });
  $("#bytes-scroll-up").addEventListener("click", () => {
    scrollPhysicalBytes(-1);
  });
  $("#bytes-scroll-down").addEventListener("click", () => {
    scrollPhysicalBytes(1);
  });
  $(".bytes-scroll").addEventListener("scroll", updateBytesScrollControls);
  $("#open-buffer-descriptor").addEventListener("click", () => {
    if (state.bufferCache?.descriptor_offset !== undefined) {
      navigate(() => selectOffset(state.bufferCache.descriptor_offset));
    }
  });
  $("#open-buffer-page").addEventListener("click", () => {
    if (state.bufferCache?.block_offset !== undefined) {
      navigate(() => selectOffset(state.bufferCache.block_offset));
    }
  });
  const jump = () => {
    const input = $("#offset-jump");
    const result = parseJump(input.value);
    if (result.error) {
      input.setCustomValidity(result.error);
      input.reportValidity();
      return;
    }
    input.setCustomValidity("");
    navigate(() => selectOffset(result.offset));
  };
  $("#offset-go").addEventListener("click", jump);
  $("#offset-jump").addEventListener("input", (event) => {
    event.target.setCustomValidity("");
  });
  $("#offset-jump").addEventListener("keydown", (event) => {
    if (event.key === "Enter") jump();
  });
  setupMemoryMapEvents();
  $("#allocation-list").addEventListener("keydown", (event) => {
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    const index = state.filteredAllocations.findIndex(
      (item) => item.id === state.selectedAllocation?.id
    );
    const movement = event.key === "ArrowDown" ? 1 : -1;
    const next = Math.max(
      0,
      Math.min(state.filteredAllocations.length - 1, index + movement)
    );
    if (state.filteredAllocations[next]) {
      navigate(() => selectAllocation(state.filteredAllocations[next]));
      event.preventDefault();
    }
  });
  window.addEventListener("resize", () => {
    setOverviewPaneHeight(currentOverviewPaneHeight());
    setBytesPaneHeight(currentBytesPaneHeight());
    if (getComputedStyle($("#left-resizer")).display !== "none") {
      setSidePaneWidth("left", currentSidePaneWidth("left"));
    }
    if (getComputedStyle($("#right-resizer")).display !== "none") {
      setSidePaneWidth("right", currentSidePaneWidth("right"));
    }
    scheduleLayoutRefresh();
  });
  window.addEventListener("keydown", (event) => {
    if (
      !event.altKey
      || event.ctrlKey
      || event.metaKey
      || event.target.closest?.("input, select, textarea")
    ) {
      return;
    }
    if (event.key === "ArrowLeft" && state.backHistory.length) {
      event.preventDefault();
      navigateHistory(-1);
    } else if (event.key === "ArrowRight" && state.forwardHistory.length) {
      event.preventDefault();
      navigateHistory(1);
    }
  });
}

function normalizeSnapshot(metadata) {
  if (
    metadata.schema_version === 1
    && !Array.isArray(metadata.segments)
    && metadata.snapshot
  ) {
    metadata.segments = [{
      id: "main",
      kind: "main",
      file: "memory.bin",
      base_address: metadata.snapshot.base_address,
      size: metadata.snapshot.size,
    }];
  }
  if (
    ![1, 2].includes(metadata.schema_version)
    || !Array.isArray(metadata.allocations)
    || !Array.isArray(metadata.types)
    || !Array.isArray(metadata.segments)
  ) {
    throw new Error("Snapshot metadata is not compatible with this viewer");
  }
  return metadata;
}

function activateSnapshotSide(side) {
  state.side = side;
  state.snapshot = state.snapshotSides[side];
  state.segments = state.snapshot.segments;
  state.segmentId = state.segments.some((segment) => segment.id === "main")
    ? "main"
    : state.segments[0].id;
  state.allAllocations = state.snapshot.allocations.map((allocation) => ({
    ...allocation,
    segment: allocation.segment || "main",
  }));
  state.allocations = state.allAllocations.filter(
    (allocation) => allocation.segment === state.segmentId
  );
  state.filteredAllocations = state.allocations;
}

async function switchSnapshotSide(side, preserveSelection = true) {
  if (!isComparison() || side === state.side) {
    applyFilters();
    return;
  }
  const selectedPair = preserveSelection ? comparisonPair() : null;
  const currentSegmentPair = segmentComparison();
  activateSnapshotSide(side);
  renderHeader();
  populateFilters();

  const selectedSource = selectedPair?.[side];
  const pairedSegment = currentSegmentPair?.[side];
  const segmentId = selectedSource?.segment
    || pairedSegment?.id
    || (state.segments.some((segment) => segment.id === "main")
      ? "main"
      : state.segments[0].id);
  await setSegment(segmentId);
  if (selectedSource) {
    const allocation = state.allAllocations.find(
      (item) => item.id === selectedSource.id
    );
    if (allocation) {
      await selectAllocation(allocation, allocation.off);
    }
  }
  updateHistoryControls();
}

async function start() {
  const loading = $("#loading");
  try {
    setupEvents();
    const comparisonResponse = await fetch(
      "/api/comparison",
      { cache: "no-store" }
    );
    if (comparisonResponse.ok) {
      state.comparison = await comparisonResponse.json();
      const [beforeResponse, afterResponse] = await Promise.all([
        fetch("/api/snapshot?snapshot=before", { cache: "no-store" }),
        fetch("/api/snapshot?snapshot=after", { cache: "no-store" }),
      ]);
      if (!beforeResponse.ok || !afterResponse.ok) {
        throw new Error("Unable to load both comparison snapshots");
      }
      state.snapshotSides.before = normalizeSnapshot(
        await beforeResponse.json()
      );
      state.snapshotSides.after = normalizeSnapshot(
        await afterResponse.json()
      );
      setupComparisonMaps();
    } else if (comparisonResponse.status === 404) {
      const response = await fetch("/api/snapshot", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      state.snapshotSides.after = normalizeSnapshot(await response.json());
    } else {
      throw new Error(`Unable to load comparison (HTTP ${
        comparisonResponse.status
      })`);
    }
    activateSnapshotSide("after");
    renderHeader();
    populateFilters();
    await setSegment(state.segmentId);
    updateHistoryControls();
    loading.remove();
    document.documentElement.dataset.ready = "true";
  } catch (error) {
    loading.textContent = `Unable to load snapshot: ${error.message}`;
  }
}

await start();
