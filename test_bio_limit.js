#!/usr/bin/env node
/* Bio character limit (150 graphemes) — frontend counter, clamp and guards. */
'use strict';

const fs = require('fs');
const path = require('path');

const root = __dirname;
const app = fs.readFileSync(path.join(root, 'app_core.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');

let pass = 0;
let fail = 0;
function check(name, ok) {
  if (ok) { pass++; console.log('  PASS ' + name); }
  else { fail++; console.log('  FAIL ' + name); }
}

function extract(name) {
  const start = app.indexOf('function ' + name + '(');
  if (start < 0) throw new Error('function not found: ' + name);
  let depth = 0;
  let i = app.indexOf('{', start);
  const begin = i;
  for (; i < app.length; i++) {
    if (app[i] === '{') depth++;
    else if (app[i] === '}') { depth--; if (depth === 0) { i++; break; } }
  }
  return app.slice(start, i);
}

const helpers = 'var BIO_MAX_CHARS = 150;\n' + ['bioCountChars', 'bioLimitChars'].map(extract).join('\n');
const api = new Function(helpers + '\nreturn { bioCountChars, bioLimitChars, BIO_MAX_CHARS };')();
const { bioCountChars, bioLimitChars } = api;

console.log('BIO_MAX_CHARS is 150');
check('constant is declared as 150', /var BIO_MAX_CHARS = 150;/.test(app));

console.log('Counts user-perceived characters');
check('empty bio counts 0', bioCountChars('') === 0);
check('null bio counts 0', bioCountChars(null) === 0);
check('149 ascii', bioCountChars('a'.repeat(149)) === 149);
check('150 ascii', bioCountChars('a'.repeat(150)) === 150);
check('151 ascii', bioCountChars('a'.repeat(151)) === 151);
check('emoji counts once', bioCountChars('😀') === 1);
check('150 emoji', bioCountChars('😀'.repeat(150)) === 150);
check('151 emoji', bioCountChars('😀'.repeat(151)) === 151);
check('ZWJ family counts once', bioCountChars('👨‍👩‍👧‍👦') === 1);
check('skin tone counts once', bioCountChars('👍🏽') === 1);
check('heart with variation selector', bioCountChars('❤️') === 1);
check('flag counts once', bioCountChars('🇮🇳') === 1);
check('devanagari syllable counts once', bioCountChars('कि') === 1);
check('mixed text counts as typed', bioCountChars('hi 😀 नमस्ते') === 8);
check('devanagari conjunct counts once', bioCountChars('स्ते') === 1);

console.log('Clamps without breaking characters');
check('text inside the limit is untouched', bioLimitChars('short bio', 150) === 'short bio');
check('ascii 151 clamps to 150', bioLimitChars('a'.repeat(151), 150).length === 150);
check('emoji 151 clamps to 150', bioCountChars(bioLimitChars('😀'.repeat(151), 150)) === 150);
check('clamp keeps whole ZWJ clusters', bioLimitChars('👨‍👩‍👧‍👦'.repeat(151), 150) === '👨‍👩‍👧‍👦'.repeat(150));

console.log('Editor markup');
check('settings bio counter exists', html.indexOf('id="editProfileBioCount"') > 0);
check('modal bio counter exists', html.indexOf('id="modalEditBioCount"') > 0);
check('settings bio input reports input', /id="editProfileBio"[^>]*oninput="onBioInput\(this\)"/.test(html));
check('modal bio input reports input', /id="modalEditBio"[^>]*oninput="onBioInput\(this\)"/.test(html));
check('message slots exist', html.indexOf('id="editProfileBioMsg"') > 0 && html.indexOf('id="modalEditBioMsg"') > 0);
check('counter starts at 0/150', (html.match(/>0\/150</g) || []).length === 2);

console.log('Save guards');
check('settings save validates bio', /async function saveProfileSettings\(\)[\s\S]{0,400}bioValidateForSave\('editProfileBio'/.test(app));
check('modal save validates bio', /async function saveUserProfileChanges\(\)[\s\S]{0,1200}bioValidateForSave\('modalEditBio'/.test(app));
check('over-long stored bio is reported when the editor opens', /bioValidateForSave\('modalEditBio', bioInp/.test(app));
check('validation never truncates the saved value', !/bioInp\.value\s*=\s*bioLimitChars/.test(app));

console.log('');
if (fail) { console.log('FAIL ' + fail + ' of ' + (pass + fail) + ' checks'); process.exit(1); }
console.log('PASS ' + pass + '/' + (pass + fail) + ' checks');
