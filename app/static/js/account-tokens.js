(function () {
  const I18N = JSON.parse(document.getElementById("account-tokens-i18n").textContent);
  const T = (key) => I18N[key] ?? key;

  document.querySelectorAll("[data-copy-target]").forEach(function (button) {
    button.addEventListener("click", function () {
      const source = document.getElementById(button.getAttribute("data-copy-target"));
      if (!source || !navigator.clipboard) return;
      navigator.clipboard.writeText(source.textContent.trim()).then(function () {
        button.textContent = T("acct_tokens_copied");
        setTimeout(function () {
          button.textContent = T("acct_tokens_copy");
        }, 2000);
      });
    });
  });
})();
