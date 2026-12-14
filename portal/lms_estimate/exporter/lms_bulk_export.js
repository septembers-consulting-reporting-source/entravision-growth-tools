/*
 * LMS bulk category export
 * 1. Open entravision.advertiserreports.com and sign in.
 * 2. Open the browser console (Cmd+Option+J on Mac, Ctrl+Shift+J on Windows).
 * 3. Paste this whole file and press Enter.
 * 4. Run:  await lmsBulkExport("Automotive")
 *    (any top level category name works, e.g. "Health Services")
 * 5. A folder picker opens first. Choose .claude-xfer/lms-forecast/data/library and allow edits.
 *    The 4 files (library JSON, categories CSV, keywords CSV, ads CSV) are written straight
 *    into that folder, not Downloads. If the picker is cancelled or unsupported, they download instead.
 */
window.lmsBulkExport = async function (rootName, opts) {
  opts = opts || {};
  var l10n = opts.l10n || 2; // English (US)
  // Ask for the folder first, while the console call still counts as a user action.
  var dir = null;
  if (opts.pickFolder !== false && window.showDirectoryPicker) {
    try { dir = await window.showDirectoryPicker({ id: "lms-library", mode: "readwrite" }); }
    catch (e) { console.warn("No folder chosen, files will download instead."); }
  }
  var inj = angular.element(document.querySelector(".ng-scope")).injector();
  var S = inj.get("RipServer");
  var tree = await S.exec("/rip/manage/json/getCategories", {
    includeCustomCategories: false, includePlatformCategories: true,
    includeNonAssignableCategories: true, l10n: l10n,
  });
  var by = {}, kids = {};
  tree.forEach(function (c) { by[c.id] = c; (kids[c.parentId] = kids[c.parentId] || []).push(c); });
  var root = tree.find(function (c) { return c.name === rootName && !by[c.parentId]; });
  if (!root) throw new Error("Top level category not found: " + rootName);
  var path = function (c) { var p = []; for (var x = c; x; x = by[x.parentId]) p.unshift(x.name); return p; };
  var list = [];
  (function walk(c) { if (c.isActive && !c.isParentDeleted) list.push(c); (kids[c.id] || []).forEach(walk); })(root);

  // Round 568: a Map, not a plain object. With {} a negative whose text is
  // the name of a built in property ("constructor", "toString") found that
  // property instead of undefined and was written to the JSON as null; the
  // Oct 27 2026 Real Estate export lost one negative that way.
  var negDict = [], negIdx = new Map(), done = {}, errors = {};
  var ni = function (p) { if (!negIdx.has(p)) { negIdx.set(p, negDict.length); negDict.push(p); } return negIdx.get(p); };
  var queue = list.filter(function (c) { return c.hasPositiveKeyphrases; }).map(function (c) { return c.id; });
  var total = queue.length;
  console.log("Pulling " + total + " categories under " + rootName + "...");

  async function worker() {
    while (queue.length) {
      var id = queue.shift();
      try {
        var d = await S.exec("/rip/manage/json/getCategoryDetail", { id: id });
        var kp = d.keyphrases || [];
        done[id] = {
          pos: kp.filter(function (k) { return !k.isNegative; }).map(function (k) { return k.encodedPhrase; }),
          neg: kp.filter(function (k) { return k.isNegative; }).map(function (k) { return ni(k.phrase); }),
          rsa: (d.responsiveSearchAds || []).map(function (a) {
            return { h: a.headlines.map(function (x) { return x.text; }), d: a.descriptions.map(function (x) { return x.text; }) };
          }),
        };
      } catch (e) { errors[id] = String(e && e.message || e); }
      var n = Object.keys(done).length + Object.keys(errors).length;
      if (n % 100 === 0) console.log(n + " / " + total);
      await new Promise(function (r) { setTimeout(r, 120); });
    }
  }
  await Promise.all([worker(), worker(), worker(), worker()]);

  var q = function (v) { v = v == null ? "" : String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
  var csv = function (rows) { return "﻿" + rows.map(function (r) { return r.map(q).join(","); }).join("\n"); };
  var mt = function (p) { return p[0] === "[" ? "Exact" : p[0] === '"' ? "Phrase" : "Broad"; };
  var clean = function (p) { return p.replace(/[\[\]"]/g, ""); };
  var cats = [["category_id", "xref_id", "name", "path", "depth", "is_leaf", "selectable_by_merchant", "assignable", "positive_keywords", "negative_keywords", "rsa_headlines", "rsa_descriptions"]];
  var kws = [["category_id", "category_name", "category_path", "keyword", "match_type", "encoded"]];
  var ads = [["category_id", "category_name", "asset_type", "position", "text", "characters"]];
  var lib = [];
  list.forEach(function (c) {
    var p = path(c), x = done[c.id], r = x && x.rsa[0];
    cats.push([c.id, c.categoryExternalId, c.name, p.join(" > "), p.length, c.isLeaf, c.isSelectableByMerchant, c.isAssignable,
      x ? x.pos.length : 0, x ? x.neg.length : 0, r ? r.h.length : 0, r ? r.d.length : 0]);
    lib.push(Object.assign({ id: c.id, xref: c.categoryExternalId, name: c.name, parentId: c.parentId, path: p,
      isLeaf: c.isLeaf, selectable: c.isSelectableByMerchant, assignable: c.isAssignable }, x || {}));
    if (!x) return;
    x.pos.forEach(function (k) { kws.push([c.id, c.name, p.join(" > "), clean(k), mt(k), k]); });
    x.rsa.forEach(function (a) {
      a.h.forEach(function (t, i) { ads.push([c.id, c.name, "Headline", i + 1, t, t.length]); });
      a.d.forEach(function (t, i) { ads.push([c.id, c.name, "Description", i + 1, t, t.length]); });
    });
  });

  var day = new Date().toISOString().slice(0, 10), slug = rootName.toLowerCase().replace(/[^a-z0-9]+/g, "_");
  var save = async function (name, text, type) {
    if (dir) {
      var fh = await dir.getFileHandle(name, { create: true });
      var w = await fh.createWritable(); await w.write(new Blob([text], { type: type })); await w.close();
      console.log("Saved " + name); return;
    }
    var a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: type }));
    a.download = name; document.body.appendChild(a); a.click(); a.remove();
  };
  await save("lms_" + slug + "_library_" + day + ".json", JSON.stringify({
    root: rootName, l10n: l10n, exported: new Date().toISOString(),
    note: "neg arrays are indexes into negativeDictionary", categories: lib, negativeDictionary: negDict, errors: errors,
  }), "application/json");
  await new Promise(function (r) { setTimeout(r, 800); });
  await save("lms_" + slug + "_categories_" + day + ".csv", csv(cats), "text/csv");
  await new Promise(function (r) { setTimeout(r, 800); });
  await save("lms_" + slug + "_keywords_" + day + ".csv", csv(kws), "text/csv");
  await new Promise(function (r) { setTimeout(r, 800); });
  await save("lms_" + slug + "_ads_" + day + ".csv", csv(ads), "text/csv");
  var summary = { categories: list.length, pulled: Object.keys(done).length, errors: Object.keys(errors).length,
    keywords: kws.length - 1, adAssets: ads.length - 1, uniqueNegatives: negDict.length };
  console.log("Done", summary);
  return summary;
};
