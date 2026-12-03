window.addEventListener('hashchange', syncNav);
syncNav();
overview(selected());
renderFilters();
renderWatch(selected());
renderResearch(selected());
