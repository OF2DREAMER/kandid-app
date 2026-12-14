#!/usr/bin/env node
/*
 * Other-user public profile: responsive contract and layout assertions.
 *
 * Two layers:
 *   1. static checks on the shipped CSS/HTML/JS (runs anywhere, no browser)
 *   2. layout checks on geometry captured by tools/peer-responsive-audit.js
 *
 * Capture geometry in any browser with:
 *   node -e "…" (see artifacts/README) or the `capturePeerResponsive` snippet
 * then assert with:
 *   node test_peer_profile_responsive.js artifacts/peer-responsive-after.json
 *
 * Geometry mode is what proves the real rendered layout: it checks that the
 * cards are not clipped, the dock is not overlapped, and the fit viewports
 * fit, from measured boxes rather than from how a screenshot looks.
 */

const fs = require("fs");
const path = require("path");

const ROOT = __dirname;
const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");
const html = fs.readFileSync(path.join(ROOT, "index.html"), "utf8");

let checks = 0;
let failures = 0;

function check(name, condition, detail) {
  checks++;
  if (condition) {
    console.log("  PASS " + name);
  } else {
    console.log("  FAIL " + name + (detail ? "  [" + detail + "]" : ""));
    failures++;
  }
}

/* ── 1. Static contract ───────────────────────────────────────────────── */
console.log("\nStatic responsive contract");

const peerStart = css.indexOf("OTHER USER PUBLIC PROFILE (peer profile)");
const peerCss = peerStart >= 0 ? css.slice(peerStart) : "";

check("peer profile CSS block is present", peerCss.length > 2000);
check(
  "the profile view is a size container",
  /#peerPublicView\s*\{[^}]*container-type:\s*size/.test(peerCss)
);
check("container queries are scoped to the profile", /@container peer \(min-height:/.test(peerCss));
check(
  "no hard max-height breakpoint drives the profile",
  !/@media\s*\(max-height:\s*900px\)/.test(peerCss)
);
check(
  "vertical spacing uses fluid container units",
  (peerCss.match(/clamp\([^)]*cqh/g) || []).length >= 8,
  "count=" + (peerCss.match(/clamp\([^)]*cqh/g) || []).length
);
check(
  "every fluid rule keeps a px fallback in front of it",
  /\.peer-hero\s*\{[^}]*height:\s*120px;[^}]*height:\s*clamp\([^)]*cqh/.test(peerCss)
);
check(
  "cover height is fluid and capped so tall views stop growing",
  /clamp\(112px,\s*[\d.]+cqh,\s*130px\)/.test(peerCss)
);
check(
  "hero controls respect the top safe area",
  /\.peer-hero-nav\s*\{[^}]*env\(safe-area-inset-top/.test(peerCss)
);
check(
  "hero controls respect the side safe areas",
  /\.peer-hero-nav\s*\{[^}]*env\(safe-area-inset-left/.test(peerCss)
);
check(
  "the 34px hero buttons still expose a 44px touch target",
  /\.peer-hero-btn::after\s*\{[^}]*inset:\s*-5px/.test(peerCss)
);
check(
  "the cover grows with the top inset so the controls are never clipped",
  /\.peer-hero\s*\{[^}]*min-height:\s*calc\(env\(safe-area-inset-top, 0px\) \+ 84px\)/.test(peerCss)
);
check(
  "moment cards keep one row of two fitted cards",
  /\.peer-moment-card\s*\{[^}]*flex:\s*0 0 calc\(\(100% - 10px\) \/ 2\)/.test(peerCss)
);
check(
  "the moments row is the only horizontal scroller",
  /\.peer-moments-row\s*\{[^}]*overflow-x:\s*auto[^}]*overflow-y:\s*hidden/.test(peerCss)
);
check(
  "the dock respects the side safe areas",
  /id="unifiedDock"[^>]*env\(safe-area-inset-left/.test(html) &&
    /id="unifiedDock"[^>]*env\(safe-area-inset-right/.test(html)
);
check(
  "the app shell uses the dynamic viewport with older fallbacks",
  /height:\s*100%\s*!important;[\s\S]{0,300}height:\s*-webkit-fill-available\s*!important;[\s\S]{0,300}height:\s*100dvh\s*!important;/.test(html)
);
check(
  "the dynamic viewport value is declared last (it must win)",
  html.indexOf("height: -webkit-fill-available !important;") < html.indexOf("height: 100dvh !important;")
);
check("the page opts into safe-area layout", /viewport-fit=cover/.test(html));
check(
  "no clip-the-section tricks in the profile CSS",
  !/\.peer-(body|section|moments-row)[^{]*\{[^}]*overflow:\s*hidden/.test(peerCss)
);
check(
  "every profile image keeps its aspect ratio",
  /\.peer-moment-card img\s*\{[^}]*object-fit:\s*cover/.test(peerCss) &&
    /\.peer-hero-img\s*\{[^}]*object-fit:\s*cover/.test(peerCss)
);
check(
  "the name, handle and bio are never line-clamped or ellipsised",
  !/\.peer-(name|handle|bio-text)[^{]*\{[^}]*(text-overflow|-webkit-line-clamp|max-height)/.test(peerCss)
);
check(
  "profile images do not shift layout when they load",
  /\.peer-moment-card\s*\{[^}]*aspect-ratio/.test(peerCss) &&
    /\.peer-hero\s*\{[^}]*height:\s*clamp/.test(peerCss)
);

/* ── 2. Layout geometry ───────────────────────────────────────────────── */
const geometryPath = process.argv[2];
if (!geometryPath) {
  console.log("\nNo geometry file given; static contract only.");
  console.log("  Run: node test_peer_profile_responsive.js artifacts/peer-responsive-after.json");
} else {
  const cases = JSON.parse(fs.readFileSync(path.resolve(ROOT, geometryPath), "utf8"));
  console.log("\nLayout geometry: " + cases.length + " captured viewports");

  const fitCases = cases.filter((c) => c.fitRequired);
  const allCases = cases;

  for (const c of allCases) {
    const tag = c.caseId + " (" + (c.nominal || "?") + ")";

    check(tag + " has no horizontal page overflow", c.doc.overflowX === 0, "overflowX=" + c.doc.overflowX);
    check(tag + " keeps the view portrait-width", c.view.overflowX === 0, "viewOverflowX=" + c.view.overflowX);
    check(tag + " renders four moments", c.cardCount === 4, "cards=" + c.cardCount);
    check(tag + " clips no moment card", c.cards.filter((card) => card.sliver).length === 0);

    const fullyVisible = c.cards.filter((card) => card.inside).length;
    check(tag + " shows exactly two whole moment cards", fullyVisible === 2, "visible=" + fullyVisible);

    check(tag + " renders exactly two Shared World cards", c.blocks.sharedCards.length === 2);
    check(tag + " stacks no profile block on another", c.overlaps.length === 0, c.overlaps.join(","));
    check(tag + " docks clear the profile content", c.dock.gapToView > 0, "gap=" + c.dock.gapToView);
    check(tag + " the shutter clears the profile content", c.dock.shutterGapToView > 0, "gap=" + c.dock.shutterGapToView);
    check(tag + " the dock stays inside the viewport", c.dock.rect.bottom <= c.viewport.innerH + 0.5, c.dock.rect.bottom + " > " + c.viewport.innerH);
    check(
      tag + " reaches the last Shared World card by scrolling",
      c.lastCardBottomAtEnd !== null && c.lastCardBottomAtEnd <= c.view.visibleH + 1,
      "last=" + c.lastCardBottomAtEnd + " visible=" + c.view.visibleH
    );
    /* A wrapped name can report 1px of scrollHeight rounding; a truncated one
       reports a whole hidden line or a horizontal overflow. */
    const notClipped = (box) => !box || (box.overflowX === 0 && box.overflowY <= 2);
    check(tag + " never clips the name", notClipped(c.text.name), JSON.stringify(c.text.name));
    check(tag + " never clips the handle", notClipped(c.text.handle), JSON.stringify(c.text.handle));
    check(tag + " never clips the bio", notClipped(c.text.bio), JSON.stringify(c.text.bio));
    check(tag + " keeps action buttons at least 40px tall", c.touch.actions.every((b) => b.h >= 40), JSON.stringify(c.touch.actions));
    check(tag + " keeps the bio text at least 12px", c.bodyFontPx >= 12, "font=" + c.bodyFontPx);
  }

  const missingFit = fitCases.filter((c) => !c.view.fits);
  check(
    "every standard-height viewport shows the whole profile without scrolling",
    missingFit.length === 0,
    missingFit.map((c) => c.caseId + " over by " + c.view.overflowBy + "px").join("; ")
  );

  console.log("\n  Fit table (intrinsic content / visible view):");
  for (const c of allCases) {
    console.log(
      "   " +
        (c.view.fits ? "FIT " : "SCROLL") +
        "  " +
        (c.nominal || "?").padEnd(9) +
        " content " +
        String(c.view.intrinsicH).padStart(6) +
        "  view " +
        String(c.view.visibleH).padStart(5) +
        "  slack " +
        String(Math.round((c.view.visibleH - c.view.intrinsicH) * 10) / 10).padStart(6)
    );
  }
}

console.log("\n" + (checks - failures) + "/" + checks + " checks passed");
if (failures > 0) {
  console.log(failures + " FAILED");
  process.exit(1);
}
