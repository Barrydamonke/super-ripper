// Puts the number of things that need the owner in the tab title: "(2) Dashboard - Disc Ripper".
// The count comes from the run summary the live stream keeps current (data-needs-count).
(function () {
  var base = document.title.replace(/^\(\d+\) /, "");

  function update() {
    var el = document.querySelector("[data-needs-count]");
    var n = el ? parseInt(el.getAttribute("data-needs-count"), 10) || 0 : 0;
    var title = (n > 0 ? "(" + n + ") " : "") + base;
    if (document.title !== title) document.title = title;
  }

  document.addEventListener("DOMContentLoaded", function () {
    update();
    new MutationObserver(update).observe(document.body, {
      childList: true, subtree: true, attributes: true, attributeFilter: ["data-needs-count"],
    });
  });
})();
