// Regression: a rejected reaction must never be announced or rendered as applied.
const fs = require('fs');
const vm = require('vm');

const src = fs.readFileSync('app_core.js', 'utf8');
const start = src.indexOf('async function triggerReaction');
const end = src.indexOf('\n}\n', start);
if (start < 0 || end < 0) {
  console.error('FAIL: triggerReaction not found in app_core.js');
  process.exit(1);
}
const fnSrc = src.slice(start, end + 3);

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { failures++; console.log('  FAIL ' + name); }
}

async function run(response) {
  const calls = { toasts: [], pills: 0 };
  const ctx = {
    playTactileFeedback: function () {},
    showToast: function (m) { calls.toasts.push(m); },
    updateCollectiveReactionPills: function () { calls.pills++; },
    apiRequest: async function () { return response; },
    console: console
  };
  vm.createContext(ctx);
  vm.runInContext(fnSrc + '\nthis.__trigger = triggerReaction;', ctx);
  await ctx.__trigger('p1', '🔥');
  return calls;
}

(async () => {
  const failed = await run({ success: false, error: 'Reaction could not be saved', code: 'REACTION_NOT_SAVED' });
  check('failed reaction does not update the pill', failed.pills === 0);
  check('failed reaction never shows the success toast', !failed.toasts.some(t => String(t).indexOf('Reacted') === 0));
  check('failed reaction shows the server error', failed.toasts.length === 1 && failed.toasts[0] === 'Reaction could not be saved');

  const ok = await run({ success: true, my_reaction: '🔥' });
  check('successful reaction updates the pill once', ok.pills === 1);
  check('successful reaction shows the success toast', ok.toasts.length === 1 && ok.toasts[0].indexOf('Reacted') === 0);

  console.log(failures === 0 ? 'ALL REACTION FAILURE FRONTEND TESTS PASSED' : failures + ' FAILURE(S)');
  process.exit(failures === 0 ? 0 : 1);
})();
