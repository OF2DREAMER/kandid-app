#!/usr/bin/env node
/*
 * Peer profile "Shared World" contract.
 *
 * Runs the real shared-context block from app_core.js against a small DOM stub.
 * It checks that Shared Communities and Mutual Connections stay visible and
 * never show made-up names when the request is empty or fails.
 *
 * Also checks the document order of the three sections:
 * Recent Moments -> Shared World -> Shared Communities -> Mutual Connections.
 */

const fs = require("fs");
const path = require("path");

const ROOT = __dirname;
const app = fs.readFileSync(path.join(ROOT, "app_core.js"), "utf8");
const html = fs.readFileSync(path.join(ROOT, "index.html"), "utf8");
const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");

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

function sliceSharedWorldBlock(source) {
  const start = source.indexOf("    // Shared World Section");
  if (start < 0) throw new Error("Shared World block not found");
  const endMarker = "\n  }\n}\nwindow.openUserProfile = openUserProfile;";
  const end = source.indexOf(endMarker, start);
  if (end < 0) throw new Error("Shared World block end not found");
  return source.slice(start, end);
}

function makeElements() {
  const ids = [
    "peerPublicSharedWorld",
    "peerPublicSharedCommCard",
    "peerPublicSharedCommText",
    "peerPublicMutualConnCard",
    "peerPublicMutualConnText"
  ];
  const elements = {};
  ids.forEach(function(id) {
    elements[id] = { id: id, style: {}, textContent: "", onclick: null };
  });
  return elements;
}

async function runBlock(response, behavior) {
  const elements = makeElements();
  const document = {
    getElementById: function(id) { return elements[id] || null; }
  };
  const calls = { campus: null, switcher: 0 };
  const openCampusPage = function(name) { calls.campus = name; };
  const openCommunitySwitcher = function() { calls.switcher++; };
  const apiRequest = async function() {
    if (behavior === "throw") throw new Error("network down");
    return response;
  };
  const block = sliceSharedWorldBlock(app);
  const factory = new Function(
    "document", "apiRequest", "userId", "openCampusPage", "openCommunitySwitcher", "console",
    "return (async () => {\n" + block + "\nreturn { world: pubSharedWorld, comm: pubSharedCommText, mutual: pubMutualConnText, commCard: pubSharedCommCard, mutualCard: pubMutualConnCard };\n})();"
  );
  const out = await factory(document, apiRequest, "u_target", openCampusPage, openCommunitySwitcher, { warn: function() {} });
  return { out: out, calls: calls };
}

(async function main() {
  console.log("Peer Shared World");

  // 1. Real data is shown.
  {
    const r = await runBlock({
      success: true,
      shared_communities: [{ id: "c1", name: "Kandid Builders" }, { id: "c2", name: "Photo Walk" }],
      mutual_connections: [{ id: "u3", name: "Mira" }, { id: "u4", name: "Rohan" }, { id: "u5", name: "Dev" }]
    });
    check("section is displayed when shared context loads", r.out.world.style.display === "block");
    check("shared communities use the real name", r.out.comm.textContent === "Kandid Builders + 1 more", r.out.comm.textContent);
    check("mutual connections use the real names", r.out.mutual.textContent === "Mira, Rohan +1", r.out.mutual.textContent);
    r.out.commCard.onclick();
    check("shared communities card keeps its campus link", r.calls.campus === "Kandid Builders", String(r.calls.campus));
    check("mutual connections card stays in the document", !!r.out.mutualCard);
  }

  // 2. Empty result: truthful text, cards stay visible.
  {
    const r = await runBlock({ success: true, shared_communities: [], mutual_connections: [] });
    check("section stays displayed with no shared context", r.out.world.style.display === "block");
    check("empty shared communities say so", r.out.comm.textContent === "No shared communities yet", r.out.comm.textContent);
    check("empty mutual connections say so", r.out.mutual.textContent === "No mutual connections yet", r.out.mutual.textContent);
    check("empty shared communities do not invent names", !/Builders|Photo Walk/.test(r.out.comm.textContent));
    r.out.commCard.onclick();
    check("empty shared communities card opens the community switcher", r.calls.switcher === 1);
  }

  // 3. Failed request: truthful text, cards stay visible.
  {
    const r = await runBlock(null, "throw");
    check("section stays displayed after a request error", r.out.world.style.display === "block");
    check("failed shared communities are labelled unavailable", r.out.comm.textContent === "Shared communities unavailable", r.out.comm.textContent);
    check("failed mutual connections are labelled unavailable", r.out.mutual.textContent === "Mutual connections unavailable", r.out.mutual.textContent);
  }

  // 4. API answers with success:false.
  {
    const r = await runBlock({ success: false, error: "Unauthenticated" });
    check("section stays displayed when the API says no", r.out.world.style.display === "block");
    check("unsuccessful shared communities are labelled unavailable", r.out.comm.textContent === "Shared communities unavailable");
    check("unsuccessful mutual connections are labelled unavailable", r.out.mutual.textContent === "Mutual connections unavailable");
  }

  // 5. DOM order.
  const grid = html.indexOf('id="peerPublicMomentsGrid"');
  const world = html.indexOf('id="peerPublicSharedWorld"');
  const comm = html.indexOf('id="peerPublicSharedCommCard"');
  const mutual = html.indexOf('id="peerPublicMutualConnCard"');
  check("Recent Moments comes before Shared World", grid >= 0 && grid < world);
  check("Shared World comes before Shared Communities", world < comm);
  check("Shared Communities comes before Mutual Connections", comm >= 0 && comm < mutual);
  check("no fabricated shared community name in the HTML", html.indexOf("Kindid Builders + 1 more") < 0);
  check("no fabricated mutual-connection sentence in the HTML", html.indexOf("You both know these people") < 0);

  // 6. Layout guard: the peer view scrolls and its sections keep full height.
  check("peer view keeps an explicit scroll range", /#peerPublicView\s*\{[^}]*min-height:\s*0/.test(css));
  check("peer sections cannot be compressed", /#peerPublicView\s*>\s*\*\s*\{[^}]*flex-shrink:\s*0/.test(css));

  console.log("\n" + (failures === 0 ? "PASS" : "FAIL") + " " + (checks - failures) + "/" + checks + " checks");
  process.exit(failures === 0 ? 0 : 1);
})().catch(function(err) {
  console.error(err);
  process.exit(1);
});
