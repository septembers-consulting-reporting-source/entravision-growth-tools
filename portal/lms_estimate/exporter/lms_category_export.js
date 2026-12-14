/*
 * LMS category exporter
 * Run inside entravision.advertiserreports.com while signed in (browser console or bookmarklet).
 * Uses the same internal calls the app itself makes, so nothing new is requested from the server.
 *
 *   await lmsExport({ url: "https://www.example.com" })          // auto match categories from a site
 *   await lmsExport({ categoryIds: [2161484] })                  // or name the categories directly
 *   await lmsExport({ url: "...", top: 5, minSimilarity: 0.8 })  // tune the auto match
 *
 * Output: a JSON package (downloaded as a file) that render.py turns into the forecast PDF.
 */
(function () {
  function rip() {
    var el = document.querySelector(".ng-scope");
    if (!el || !window.angular) throw new Error("Open advertiserreports and sign in first.");
    var inj = angular.element(el).injector();
    return { server: inj.get("RipServer"), ctx: inj.get("RipContext") };
  }

  function withTimeout(promise, ms, label) {
    return Promise.race([
      promise,
      new Promise(function (_, reject) {
        setTimeout(function () { reject(new Error(label + " timed out. Session may have expired, sign in again.")); }, ms);
      }),
    ]);
  }

  async function lmsExport(opts) {
    opts = opts || {};
    var l10n = opts.l10n || 2; // 2 = English (US)
    var top = opts.top || 10;
    var minSim = opts.minSimilarity || 0.7; // same threshold the app uses
    var r = rip();
    var S = r.server;

    // Full tree once: used for paths and to keep only categories that can serve
    var tree = await withTimeout(
      S.exec("/rip/manage/json/getCategories", {
        l10n: l10n,
        includeOnlyCategoriesWithPositiveKeyphrase: true,
        includeCustomCategories: false,
      }, { cache: true }),
      60000, "Category tree"
    );
    var byId = {};
    tree.forEach(function (c) { byId[c.id] = c; });
    function path(c) {
      var p = [];
      for (var x = c; x; x = byId[x.parentId]) p.unshift(x.name);
      return p;
    }

    // Auto categories: URL similarity, the same call Estimates uses for its Suggestions tab
    var matches = [];
    var googleIdeas = [];
    if (opts.url) {
      var sug = await withTimeout(
        S.exec("/rip/manage/json/getCategorySuggestions", { url: opts.url }), 60000, "Category suggestions"
      );
      googleIdeas = (sug.googleKeyphrases || []).slice(0, 50);
      matches = (sug.suggestions || [])
        .filter(function (s) { return s.similarity >= minSim && byId[s.categoryId] && byId[s.categoryId].l10nEnum === l10n; })
        .sort(function (a, b) { return b.similarity - a.similarity; })
        .slice(0, top)
        .map(function (s, i) {
          var c = byId[s.categoryId];
          return { rank: i + 1, id: c.id, sim: +s.similarity.toFixed(3), path: path(c).join(" > "), selectable: !!c.isSelectableByMerchant };
        });
    }

    var ids = opts.categoryIds && opts.categoryIds.length
      ? opts.categoryIds
      : matches.filter(function (m) { return m.selectable; }).slice(0, opts.pick || 1).map(function (m) { return m.id; });
    if (!ids.length) throw new Error("No selectable category found. Pass categoryIds or lower minSimilarity.");

    var categories = [];
    for (var i = 0; i < ids.length; i++) {
      var d = await withTimeout(S.exec("/rip/manage/json/getCategoryDetail", { id: ids[i] }), 30000, "Category detail");
      var kp = d.keyphrases || [];
      var rsa = (d.responsiveSearchAds || [])[0] || { headlines: [], descriptions: [] };
      categories.push({
        id: d.id,
        xref: d.categoryExternalId,
        name: d.name,
        path: byId[d.id] ? path(byId[d.id]) : [d.parentName, d.name],
        positives: kp.filter(function (k) { return !k.isNegative; }).map(function (k) { return k.encodedPhrase; }),
        negatives: kp.filter(function (k) { return k.isNegative; }).map(function (k) { return k.phrase; }),
        rsa: {
          headlines: rsa.headlines.map(function (h) { return h.text; }),
          descriptions: rsa.descriptions.map(function (x) { return x.text; }),
        },
      });
    }

    var pkg = {
      estimate: {
        name: opts.name || categories[0].name,
        prepared_for: opts.preparedFor || "",
        prepared_by: r.ctx.currentUser ? r.ctx.currentUser.name : "",
        url: opts.url || "",
        date: new Date().toISOString().slice(0, 10),
        expires_days: 90,
        language: "English",
        network: "Google Search",
      },
      geo: opts.geo || null,
      category: categories[0],
      extra_categories: categories.slice(1),
      category_matches: matches,
      google_ideas: googleIdeas,
      tiers: opts.tiers || [2500, 5000, 10000],
      lead_rates: opts.leadRates || [0.03, 0.05, 0.08],
    };

    var blob = new Blob([JSON.stringify(pkg, null, 1)], { type: "application/json" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "lms_package_" + categories[0].id + ".json";
    if (opts.download !== false) a.click();
    return pkg;
  }

  window.lmsExport = lmsExport;
})();
