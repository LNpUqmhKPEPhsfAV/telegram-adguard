(function () {
  "use strict";

  // Dangerous / irreversible admin actions ask for confirmation first.
  // Capture phase so a cancelled confirm also wins over later listeners.
  document.addEventListener(
    "submit",
    function (event) {
      var form = event.target;
      if (!(form instanceof HTMLFormElement)) {
        return;
      }
      var message = form.getAttribute("data-confirm");
      if (message && !window.confirm(message)) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    },
    true
  );
})();
