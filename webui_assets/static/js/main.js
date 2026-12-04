/* Запуск интерфейса: иконки и тема, маршрут из адреса, опрос статуса. */
(function () {
  'use strict';
  const App = window.App;
  App.hydrateIcons();
  App.theme.paint();
  App.festive.paint();
  setInterval(App.festive.paint, 60 * 60 * 1000);  // отсчёт до праздника меняется раз в сутки
  App.route();
  App.startPolling();
  App.loadSupporters();
  setInterval(App.loadSupporters, 15 * 60 * 1000);
  if (App.yearSummary && App.yearSummary.shouldAutoOpen && App.yearSummary.shouldAutoOpen()) {
    App.yearSummary.open();
  } else if (App.nyGame && App.nyGame.shouldAutoOpen && App.nyGame.shouldAutoOpen()) {
    App.nyGame.open();
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) App.refresh(); });
})();
