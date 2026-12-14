/* Round 130: the white label color's live preview, on the agency's White
   label page (a client never has a color of its own). The server checks
   every color it is sent; this only shows, as the person picks, what the
   color looks like on a button and whether white text on it is readable
   (4.5 to 1, the same rule the server applies). Without this script the
   form still works.

   Round 132: with a text color field on the form ([data-bc-text], empty
   for automatic), the pair is what is checked, as the server does: the
   text color on the brand color reaches 4.5 to 1, and with none chosen,
   white or the ink color, whichever contrasts more. The text color is set
   as --bct beside --bc on the preview area, so every preview under it (the
   header bar, the sign in card, the email) takes both as they change. An
   empty brand color field there means nothing is saved yet: the picker's
   suggestion is shown. */
(function () {
  var HEX = /^#[0-9A-Fa-f]{6}$/;
  var NEED = 4.5;

  function channel(c) {
    var s = c / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  }
  function luminance(hex) {
    var r = parseInt(hex.slice(1, 3), 16), g = parseInt(hex.slice(3, 5), 16), b = parseInt(hex.slice(5, 7), 16);
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
  }
  function whiteContrast(hex) {
    return 1.05 / (luminance(hex) + 0.05);
  }
  var INK = '#17283B';
  function contrast(a, b) {
    var la = luminance(a), lb = luminance(b);
    return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
  }
  function autoText(bg) {
    return contrast('#FFFFFF', bg) >= contrast(INK, bg) ? '#FFFFFF' : INK;
  }
  function said(r) {
    return (Math.floor(r * 10) / 10).toFixed(1);
  }

  function mount(form) {
    if (!form || form.getAttribute('data-bc-ready') === '1') return;
    var picker = form.querySelector('[data-bc-input]');
    var text = form.querySelector('[data-bc-hex]');
    var preview = form.querySelector('[data-bc-preview]');
    var verdict = form.querySelector('[data-bc-verdict]');
    if (!picker || !text || !preview || !verdict) return;
    form.setAttribute('data-bc-ready', '1');
    var tPick = form.querySelector('[data-bc-text-input]');
    var tHex = form.querySelector('[data-bc-text]');

    function pair(v, suggested) {
      var t = String(tHex.value || '').trim();
      if (t && !HEX.test(t)) {
        verdict.textContent = 'Enter the text color as # and six hex digits, like #FFFFFF, or leave it empty so one is picked for you.';
        verdict.setAttribute('data-ok', '0');
        return;
      }
      var tc = t ? t.toUpperCase() : autoText(v);
      preview.style.setProperty('--bct', tc);
      if (!t && tPick) tPick.value = tc.toLowerCase();
      var ratio = contrast(tc, v), ok = ratio >= NEED;
      var lead = suggested ? 'No color saved yet; the preview shows a suggestion. ' : '';
      var words;
      if (t) {
        words = ok ? 'Text reaches ' + said(ratio) + ' to 1 on the brand color. Readable.'
                   : 'Text reaches ' + said(ratio) + ' to 1 on the brand color; it needs 4.5. Choose a text color with more contrast.';
      } else {
        words = ok ? 'No text color chosen, so ' + (tc === '#FFFFFF' ? 'white' : 'dark') + ' text is used: it reaches ' + said(ratio) + ' to 1. Readable.'
                   : 'Neither white nor dark text reaches 4.5 to 1 on this color; the better reaches ' + said(ratio) + '. Choose a darker shade, or a lighter one.';
      }
      verdict.textContent = lead + words;
      verdict.setAttribute('data-ok', ok ? '1' : '0');
    }

    function show() {
      var v = String(text.value || '').trim();
      var suggested = false;
      if (!v && tHex) {
        v = String(picker.value || '').trim();
        suggested = true;
      }
      if (!HEX.test(v)) {
        verdict.textContent = 'Enter the color as # and six hex digits, like #1F5FBF.';
        verdict.setAttribute('data-ok', '0');
        return;
      }
      v = v.toUpperCase();
      preview.style.setProperty('--bc', v);
      if (tHex) {
        pair(v, suggested);
        return;
      }
      var ratio = whiteContrast(v);
      var shown = (Math.floor(ratio * 10) / 10).toFixed(1);
      if (ratio >= NEED) {
        verdict.textContent = 'White text reaches ' + shown + ' to 1. Readable.';
        verdict.setAttribute('data-ok', '1');
      } else {
        verdict.textContent = 'White text reaches ' + shown + ' to 1; it needs 4.5. Choose a darker shade.';
        verdict.setAttribute('data-ok', '0');
      }
    }

    picker.addEventListener('input', function () {
      text.value = String(picker.value || '').toUpperCase();
      show();
    });
    text.addEventListener('input', function () {
      var v = String(text.value || '').trim();
      if (HEX.test(v)) picker.value = v.toLowerCase();
      show();
    });
    if (tPick && tHex) {
      tPick.addEventListener('input', function () {
        tHex.value = String(tPick.value || '').toUpperCase();
        show();
      });
      tHex.addEventListener('input', function () {
        var t = String(tHex.value || '').trim();
        if (HEX.test(t)) tPick.value = t.toLowerCase();
        show();
      });
    }
    show();
  }

  function mountAll() {
    var forms = document.querySelectorAll('form[data-brand-color]');
    for (var i = 0; i < forms.length; i++) mount(forms[i]);
  }

  window.septBrandColor = { mountAll: mountAll, whiteContrast: whiteContrast, contrast: contrast, autoText: autoText };
  // Mounting twice is harmless (each form is marked), so it runs now for
  // whatever is parsed and again once the whole document is.
  mountAll();
  document.addEventListener('DOMContentLoaded', mountAll);
  document.addEventListener('turbo:load', mountAll);
  document.addEventListener('turbo:frame-load', mountAll);
})();
