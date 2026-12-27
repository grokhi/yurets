(() => {
  const periods = document.querySelectorAll('#period button');
  let days = '30';
  const status = document.getElementById('status');
  function duration(seconds) {
    if (seconds > 0 && seconds < 1) return '< 1 с';
    const whole = Math.floor(seconds);
    if (whole < 60) return `${whole} с`;
    if (whole < 3600) return `${Math.floor(whole / 60)} мин ${whole % 60} с`;
    return `${Math.floor(whole / 3600)} ч ${Math.floor(whole % 3600 / 60)} мин`;
  }
  const when = stamp => new Date(stamp * 1000).toLocaleString('ru-RU');
  const observationLabel = value => ({passed: 'Пройдена', not_passed: 'Не пройдена',
    unavailable: 'Недоступна', pending: 'Нет завершённого результата', not_checked: 'Не проверялось'}[value] || 'Не проверялось');
  const listener = id => id.slice(0, 6);
  const country = code => {
    if (!code || code === 'unknown') return 'Не определена';
    try { return new Intl.DisplayNames(['ru'], {type: 'region'}).of(code); }
    catch (_) { return code; }
  };
  function rows(id, data) {
    const body = document.getElementById(id);
    body.replaceChildren(...data.map(values => {
      const row = document.createElement('tr');
      for (const value of values) {
        const cell = document.createElement('td');
        cell.textContent = String(value ?? '—');
        row.append(cell);
      }
      return row;
    }));
    if (!data.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td'); cell.textContent = 'Пока нет данных';
      row.append(cell); body.append(row);
    }
  }
  let generation = 0;
  async function load() {
    const current = ++generation;

    try {
      const response = await fetch(`/api/analytics?days=${days}`, {cache: 'no-store'});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (current !== generation) return;
      const totals = data.totals;
      const metrics = [
        [totals.listening_now, 'Сейчас слушают'],
        [totals.listeners, 'Уникальных слушателей'],
        [duration(totals.listening_seconds), 'Всего прослушано'],
        [duration(totals.median_seconds), 'Медиана сеанса'],
        [`${totals.sessions_over_minute} из ${totals.sessions}`, 'Сеансов от минуты'],
        [days === '1' || !totals.listeners ? '—' : `${totals.returning_percent.toLocaleString('ru-RU')} %`, 'Вернулись в другой день'],
      ];
      document.getElementById('metrics').replaceChildren(...metrics.map(([value, label]) => {
        const row = document.createElement('tr');
        const heading = document.createElement('th'); heading.scope = 'row'; heading.textContent = label;
        const cell = document.createElement('td'); cell.textContent = value;
        row.append(heading, cell); return row;
      }));
      rows('listeners', data.listeners.map(s => [listener(s.visitor_id), country(s.country), s.days, duration(s.listening_seconds)]));
      rows('countries', data.countries.map(c => [country(c.country), c.listeners, duration(c.listening_seconds)]));
      rows('daily', data.daily.map(d => [d.day.split('-').reverse().join('.'), d.listeners, duration(d.listening_seconds)]));
      rows('details', data.details.map(v => [when(v.at), listener(v.visitor_id), v.ip, observationLabel(v.observation_status), v.user_agent]));
      document.getElementById('notes').textContent = `История хранится ${data.retention_days} дней. ` +
        (data.geoip_available ? 'Страна определяется приблизительно по IP и может меняться при использовании VPN.' : 'Определение стран ещё не подключено.');
      document.getElementById('observation-note').textContent = data.observation.enabled
        ? 'Turnstile работает только для наблюдения. Результат не влияет на подсчёт или доступ к эфиру.'
        : 'Turnstile отключён.';
      const credit = document.getElementById('credit');
      credit.replaceChildren();
      if (data.geoip_provider === 'DB-IP Lite') {
        const link = document.createElement('a');
        link.href = 'https://db-ip.com';
        link.textContent = 'IP Geolocation by DB-IP';
        credit.append(link);
      }
      status.textContent = '';
    } catch (_) { if (current === generation) status.textContent = 'Не удалось загрузить статистику. Попробуйте снова.'; }
  }
  for (const button of periods) {
    button.addEventListener('click', () => {
      days = button.value;
      for (const option of periods) option.setAttribute('aria-pressed', String(option === button));
      status.textContent = 'Загрузка…';
      load();
    });
  }
  load(); setInterval(load, 30000);
})();
