// Quick runs: the search presets, one click each. For the days a scheduled
// run was missed because the computer was off.
let _quickPoll = null;
let _quickWasRunning = false;

async function loadQuickRuns() {
  const el = document.getElementById('quickruns-content');
  const data = await api('/api/quickruns');
  if (!data) { el.innerHTML = offlineState(); return; }
  if (data.error) {
    el.innerHTML = emptyState(icon('alert'), 'Couldn\'t load the runs', escHtml(data.error));
    return;
  }

  const running = !!data.running;
  const head = '<p class="muted" style="font-size:13px;margin:0 0 16px">' +
    (data.provider
      ? 'Searches with ' + escHtml(data.provider) + '. Each run spends at most $' + data.cap.toFixed(2) +
        ' and then reads the new companies\' websites (free). Runs while this dashboard is open on your computer.'
      : 'No search key is set, so nothing can run yet.') + '</p>';

  el.innerHTML = head + '<div class="card" style="padding:0">' + data.cards.map(c => {
    const off = !!c.problem;
    const busy = running;
    return '<div class="queue-item ' + (off ? '' : 'good') + '">' +
      '<div class="qtext"><div class="qtitle">' + escHtml(c.title) + '</div>' +
      '<div class="qdetail">' + escHtml(c.blurb) + '</div>' +
      '<div class="qdetail">' + (off
        ? escHtml(c.problem)
        : c.queries + ' search' + (c.queries === 1 ? '' : 'es') + ', about $' + c.cost.toFixed(3) + '. ' + lastRunLine(c.last)) +
      '</div></div>' +
      '<button class="btn btn-primary btn-sm" onclick="startQuickRun(\'' + c.key + '\', this)"' +
        (off || busy ? ' disabled' : '') + '>' +
        (busy ? 'Busy…' : 'Run now') + '</button></div>';
  }).join('') + '</div>' +
  '<div id="quickruns-result"></div>';

  renderQuickResult(data.last_report, running);

  if (running && !_quickPoll) {
    _quickPoll = setInterval(loadQuickRuns, 4000);
  } else if (!running && _quickPoll) {
    clearInterval(_quickPoll);
    _quickPoll = null;
  }
  if (_quickWasRunning && !running) showToast('Run finished.', 'success');
  _quickWasRunning = running;
}

function lastRunLine(last) {
  if (!last) return 'Never run.';
  const who = last.source === 'dashboard' ? 'from the dashboard' : 'scheduled or from the terminal';
  if (!last.ok) return 'Last run ' + relTime(last.at) + ' (' + who + ') did not complete' +
    (last.error ? ': ' + escHtml(last.error) : '') + '.';
  return 'Last run ' + relTime(last.at) + ' (' + who + '): ' + last.new_companies + ' new compan' +
    (last.new_companies === 1 ? 'y' : 'ies') + ', ' + last.known_companies + ' already known, $' +
    Number(last.cost || 0).toFixed(2) + '.';
}

function renderQuickResult(r, running) {
  const el = document.getElementById('quickruns-result');
  if (!el) return;
  if (running) { el.innerHTML = '<p class="muted" style="font-size:13px;margin-top:16px">Running… this takes a minute or two.</p>'; return; }
  if (!r) { el.innerHTML = ''; return; }
  if (r.stopped === 'failed' || (r.errors && r.errors.length && !r.queries_succeeded)) {
    el.innerHTML = '<div class="test-result error" style="margin-top:16px">The run did not complete: ' +
      escHtml((r.errors || ['unknown error'])[0]) + '</div>';
    return;
  }
  el.innerHTML = '<div class="estimate-box" style="margin-top:16px"><div class="qtitle">Last run from this page</div>' +
    '<div class="muted" style="font-size:13px;margin-top:4px">' + (r.found || 0) + ' results &middot; ' +
    (r.new_companies || 0) + ' new companies, ' + (r.known_companies || 0) + ' already known &middot; ' +
    (r.junk || 0) + ' filtered out &middot; ' + (r.profiled_companies || 0) + ' websites read &middot; $' +
    Number(r.actual_cost || 0).toFixed(2) + '</div></div>';
}

async function startQuickRun(key, btn) {
  btn.disabled = true;
  btn.textContent = 'Starting…';
  const data = await api('/api/quickruns/' + encodeURIComponent(key) + '/run', {method: 'POST'});
  if (data && data.success) {
    showToast('Started — ' + data.queries + ' search' + (data.queries === 1 ? '' : 'es') + '.', 'success');
  } else {
    showToast((data && data.message) || 'Could not start.', 'error');
  }
  loadQuickRuns();
}
