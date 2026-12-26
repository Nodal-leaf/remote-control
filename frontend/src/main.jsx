import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import Shell from './Shell.jsx';
import './style.css';

async function request(path, { csrf, method = 'GET', body, signal } = {}) {
  const headers = {};
  if (csrf) headers['X-CSRF-Token'] = csrf;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    method, headers, signal, body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = typeof data.detail === 'string' ? data.detail : `Request failed (${response.status}).`;
    throw Object.assign(new Error(message), { status: response.status });
  }
  return data;
}

function isPhoneBrowser() {
  const agent = navigator.userAgent;
  return navigator.userAgentData?.mobile === true || /Android|iPhone|iPad|iPod/i.test(agent) ||
    (/Macintosh/i.test(agent) && navigator.maxTouchPoints > 1) ||
    (Math.min(screen.width, screen.height) <= 600 && window.matchMedia('(pointer: coarse)').matches);
}

function useDashboard(csrf, onExpired, isPhone) {
  const [state, setState] = useState(null);
  const [connected, setConnected] = useState(false);
  const [incoming, setIncoming] = useState([]);
  useEffect(() => {
    if (!csrf) {
      setState(null);
      setConnected(false);
      return;
    }
    let stopped = false;
    let socket;
    let retry;
    let watchdog;
    let delay = 1000;
    let lastReading = 0;
    const controller = new AbortController();

    function schedule() {
      if (stopped) return;
      setConnected(false);
      retry = window.setTimeout(connect, delay);
      delay = Math.min(10000, delay * 2);
    }

    async function connect() {
      try {
        const snapshot = await request('/api/state', { signal: controller.signal });
        if (stopped) return;
        setState(snapshot);
        const url = new URL('/ws', window.location.href);
        url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
        if (isPhone) url.searchParams.set('device', 'phone');
        socket = new WebSocket(url);
        lastReading = Date.now();
        socket.onmessage = ({ data }) => {
          if (stopped) return;
          const { state: liveState, sample, uptime_seconds: uptimeSeconds, phone_messages: phoneMessages } = JSON.parse(data);
          if (phoneMessages?.length) setIncoming(previous => [...previous, ...phoneMessages].slice(0, 20));
          if (sample) {
            setConnected(true);
            delay = 1000;
            lastReading = Date.now();
          }
          setState(previous => {
            const metrics = previous.metrics;
            const addSample = sample && sample.at > (metrics.at(-1)?.at ?? 0);
            return {
              ...previous, ...liveState,
              uptime_seconds: uptimeSeconds ?? previous.uptime_seconds,
              metrics: addSample ? [...metrics, sample].slice(-300) : metrics,
            };
          });
        };
        socket.onclose = schedule;
        socket.onerror = () => socket.close();
      } catch (error) {
        if (stopped) return;
        if (error.status === 401) onExpired();
        else schedule();
      }
    }

    connect();
    watchdog = window.setInterval(() => {
      if (socket && socket.readyState <= WebSocket.OPEN && Date.now() - lastReading > 6000) {
        setConnected(false);
        socket.close();
      }
    }, 1500);
    return () => {
      stopped = true;
      controller.abort();
      window.clearTimeout(retry);
      window.clearInterval(watchdog);
      socket?.close();
    };
  }, [csrf, onExpired, isPhone]);
  return { state, connected, message: incoming[0], dismissMessage: () => setIncoming(previous => previous.slice(1)) };
}

function Metric({ label, variant, value, history, detail, id }) {
  const latest = history.at(-1)?.at;
  const points = history.map(sample => {
    const x = Math.max(0, 320 - (latest - sample.at) * 320 / 300000);
    return `${x},${94 - 0.88 * sample[id]}`;
  });
  const area = points.length > 1 ? `${points[0].split(',')[0]},96 ${points.join(' ')} 320,96` : '';
  return <article className={`panel metric ${variant}`}>
    <div className="metric-summary">
      <h3>{label}</h3>
      <strong>{value === undefined ? '—' : `${Math.round(value)}%`}</strong>
      <p>{detail}</p>
    </div>
    <svg className="chart" viewBox="0 0 320 96" preserveAspectRatio="none" aria-hidden="true">
      <path className="grid-lines" d="M0 8H320 M0 29H320 M0 51H320 M0 73H320 M0 94H320 M80 8V94 M160 8V94 M240 8V94" />
      {area && <polygon className="fill" points={area} />}
      {points.length > 1 && <polyline className="line" points={points.join(' ')} vectorEffect="non-scaling-stroke" />}
    </svg>
    <div className="chart-labels"><span>5 min ago</span><span>Latest</span></div>
  </article>;
}

function Battery({ battery }) {
  let status = 'Waiting for readings';
  if (battery === null) status = 'Battery reading unavailable';
  else if (battery?.plugged_in === true) status = 'Plugged in';
  else if (battery?.plugged_in === false) status = 'On battery';
  else if (battery) status = 'Power source unknown';

  return <article className="panel metric battery-card">
    <h3>Battery</h3>
    <div className="battery-reading">
      <strong>{battery ? `${Math.round(battery.percent)}%` : '—'}</strong>
      <p>{status}</p>
    </div>
  </article>;
}

function Uptime({ seconds }) {
  if (seconds == null) return <span className="uptime">Uptime —</span>;
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds / 3600) % 24;
  const minutes = Math.floor(seconds / 60) % 60;
  const clock = [hours, minutes, seconds % 60].map(part => String(part).padStart(2, '0')).join(':');

  return <span className="uptime">
    Uptime <time dateTime={`PT${seconds}S`}>{days > 0 && `${days}d `}{clock}</time>
  </span>;
}

function SignIn({ onSignIn, initializing }) {
  const [secret, setSecret] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const result = await request('/api/login', { method: 'POST', body: { passphrase: secret } });
      onSignIn(result.csrf);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setSecret('');
      setBusy(false);
    }
  }
  return <main className="sign-in">
    <div className="panel sign-in-panel">
      <span className="brand-icon" aria-hidden="true">⌘</span>
      <h1>Laptop Dashboard</h1>
      {initializing ? <p role="status">Checking session…</p> : <form onSubmit={submit}>
        <label htmlFor="sign-in-password">Dashboard passphrase</label>
        <input id="sign-in-password" name="password" type="password" autoComplete="current-password" value={secret}
          onChange={event => setSecret(event.target.value)} maxLength={256} required />
        {error && <p className="error" role="alert">{error}</p>}
        <button className="primary" disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button>
      </form>}
    </div>
  </main>;
}

const statuses = {
  running: 'Running', succeeded: 'Completed', failed: 'Failed', timed_out: 'Timed out',
};
const gib = bytes => `${(bytes / 1024 ** 3).toFixed(1)} GiB`;

const formatSize = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
function fileSize(bytes) {
  if (bytes >= 1_000_000) return `${formatSize.format(bytes / 1_000_000)} MB`;
  if (bytes >= 1_000) return `${formatSize.format(bytes / 1_000)} KB`;
  return `${bytes} B`;
}

function Processes({ processes }) {
  const [ranking, setRanking] = useState('by_cpu');
  const rows = processes?.[ranking] ?? [];
  let empty = 'Waiting for process readings';
  if (processes === null) empty = 'Process readings unavailable';
  else if (processes?.by_ram.length === 0) empty = 'No processes found';
  else if (processes) empty = 'Measuring CPU usage…';

  return <details className="panel processes">
    <summary>Processes</summary>
    <div className="process-body">
      <div className="button-row" role="group" aria-label="Rank processes by">
        <button type="button" aria-pressed={ranking === 'by_cpu'} onClick={() => setRanking('by_cpu')}>CPU</button>
        <button type="button" aria-pressed={ranking === 'by_ram'} onClick={() => setRanking('by_ram')}>RAM</button>
      </div>
      {rows.length === 0 ? <p>{empty}</p> : <>
        <table className="process-table" aria-label={ranking === 'by_cpu' ? 'Top processes by CPU' : 'Top processes by RAM'}>
          <thead><tr><th scope="col">Process</th><th scope="col">CPU</th><th scope="col">RAM</th></tr></thead>
          <tbody>{rows.map(row => <tr key={row.pid}>
            <th scope="row">{row.name || 'Unknown process'} <span>PID {row.pid}</span></th>
            <td>{row.cpu_percent === null ? '—' : `${formatSize.format(row.cpu_percent)}%`}</td>
            <td>{row.ram_bytes >= 1024 ** 3
              ? gib(row.ram_bytes)
              : `${formatSize.format(row.ram_bytes / 1024 ** 2)} MiB`}</td>
          </tr>)}</tbody>
        </table>
        <p>100% CPU equals one fully used core.</p>
      </>}
    </div>
  </details>;
}

function OpenLink({ csrf, disabled }) {
  const [url, setUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(null);

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setNotice(null);
    try {
      await request('/api/links/open', { method: 'POST', csrf, body: { url: url.trim() } });
      setUrl('');
      setNotice({ message: 'Link sent to Firefox on the laptop.' });
    } catch (error) {
      setNotice({ message: error.message, error: true });
    } finally {
      setBusy(false);
    }
  }

  return <form className="link-form" onSubmit={submit}>
    <label htmlFor="open-url">Open a link in Firefox</label>
    <div className="form-row">
      <input id="open-url" type="text" inputMode="url" value={url} onChange={event => setUrl(event.target.value)}
        placeholder="example.com" autoCapitalize="off" autoCorrect="off" spellCheck={false}
        disabled={disabled || busy} maxLength={4096} required />
      <button disabled={disabled || busy}>{busy ? 'Opening…' : 'Open on laptop'}</button>
    </div>
    {notice && <p className={notice.error ? 'error' : undefined} role={notice.error ? 'alert' : 'status'}>{notice.message}</p>}
  </form>;
}

function MessageComposer({ csrf, disabled, desktopAvailable, isPhone }) {
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(null);
  const unavailable = disabled || (isPhone && !desktopAvailable);

  async function submit(event) {
    event.preventDefault();
    if (unavailable || busy || !text.trim()) return;
    setBusy(true);
    setNotice(null);
    try {
      await request(isPhone ? '/api/messages' : '/api/messages/phone', { method: 'POST', csrf, body: { text } });
      setText('');
      setNotice({ message: 'Message sent.' });
    } catch (error) {
      setNotice({ message: error.message, error: true });
    } finally {
      setBusy(false);
    }
  }

  return <section className="panel actions wide-panel" aria-labelledby="messages-heading">
    <h2 id="messages-heading">Messages</h2>
    <form className="message-form" onSubmit={submit}>
      <label htmlFor="message-text">Your message</label>
      <textarea id="message-text" rows={3} maxLength={4096} required
        disabled={unavailable || busy} value={text} onChange={event => { setText(event.target.value); setNotice(null); }} />
      <button disabled={unavailable || busy || !text.trim()}>{busy ? 'Sending…' : 'Send message'}</button>
      {isPhone && !desktopAvailable && <p>Sign in to GNOME on the laptop to receive a popup.</p>}
      {notice && <p className={notice.error ? 'error' : undefined} role={notice.error ? 'alert' : 'status'}>{notice.message}</p>}
    </form>
  </section>;
}

function MessagePopup({ message, onDismiss }) {
  const dialog = useRef(null);
  const [notice, setNotice] = useState(null);
  useEffect(() => { dialog.current.showModal(); }, []);

  async function copy() {
    try {
      await navigator.clipboard.writeText(message.text);
      setNotice({ message: 'Copied to clipboard.' });
    } catch {
      setNotice({ message: 'Select the message text to copy it manually.', error: true });
    }
  }

  return <dialog ref={dialog} className="panel message-popup" aria-labelledby="message-popup-title"
    onCancel={event => { event.preventDefault(); onDismiss(); }}>
    <h2 id="message-popup-title">Message from your laptop</h2>
    <p className="message-text" tabIndex={0}>{message.text}</p>
    {notice && <p className={notice.error ? 'error' : undefined} role={notice.error ? 'alert' : 'status'}>{notice.message}</p>}
    <div className="button-row dialog-buttons">
      <button type="button" onClick={onDismiss}>Dismiss</button>
      <button type="button" onClick={copy}>Copy</button>
    </div>
  </dialog>;
}

function uploadFile(xhr, file, csrf, updateProgress) {
  return new Promise((resolve, reject) => {
    xhr.upload.onprogress = event => {
      if (event.lengthComputable && event.total) updateProgress(Math.round(100 * event.loaded / event.total));
    };
    xhr.onload = () => {
      if (xhr.status === 201) resolve(xhr.response);
      else reject(new Error(xhr.response?.detail ?? `Upload failed (${xhr.status}).`));
    };
    xhr.onerror = () => reject(new Error('Connection lost during upload. Try again.'));
    xhr.onabort = () => reject(new DOMException('Upload cancelled.', 'AbortError'));
    xhr.open('POST', `/api/files?name=${encodeURIComponent(file.name)}`);
    xhr.responseType = 'json';
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.setRequestHeader('X-CSRF-Token', csrf);
    xhr.send(file);
  });
}

function FileTransfers({ csrf, disabled }) {
  const [showSharedFiles, setShowSharedFiles] = useState(false);
  const [listing, setListing] = useState(null);
  const [listError, setListError] = useState('');
  const [loading, setLoading] = useState(false);
  const [file, setFile] = useState(null);
  const [progress, setProgress] = useState(null);
  const [notice, setNotice] = useState(null);
  const activeList = useRef(null);
  const activeUpload = useRef(null);
  const picker = useRef(null);

  const refresh = useCallback(async () => {
    activeList.current?.abort();
    const controller = new AbortController();
    activeList.current = controller;
    setLoading(true);
    setListError('');
    try {
      const next = await request('/api/files', { signal: controller.signal });
      if (!controller.signal.aborted) setListing(next);
    } catch (error) {
      if (!controller.signal.aborted) setListError(error.message);
    } finally {
      if (activeList.current === controller) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!disabled) refresh();
    return () => activeList.current?.abort();
  }, [disabled, refresh]);

  useEffect(() => () => activeUpload.current?.abort(), []);

  async function send(event) {
    event.preventDefault();
    if (!file || activeUpload.current) return;
    const limit = listing?.limit_bytes;
    if (limit && file.size > limit) {
      setNotice({ message: `Files can be up to ${fileSize(limit)}.`, error: true });
      return;
    }
    setNotice(null);
    setProgress(0);
    const xhr = new XMLHttpRequest();
    activeUpload.current = xhr;
    try {
      const saved = await uploadFile(xhr, file, csrf, setProgress);
      if (!picker.current) return;
      setFile(null);
      picker.current.value = '';
      setNotice({ message: `Uploaded ${saved.name}.` });
      await refresh();
    } catch (error) {
      if (error.name !== 'AbortError') setNotice({ message: error.message, error: true });
    } finally {
      activeUpload.current = null;
      setProgress(null);
    }
  }

  const uploading = progress !== null;
  return <section className="panel actions wide-panel" aria-labelledby="files-heading">
    <div className="section-heading">
      <h2 id="files-heading">File transfers</h2>
      <button type="button" aria-expanded={showSharedFiles} aria-controls="shared-files" onClick={() => {
        setShowSharedFiles(!showSharedFiles);
        if (!showSharedFiles && !disabled && !loading) refresh();
      }}>{showSharedFiles ? 'Hide shared files' : 'Show shared files'}</button>
    </div>
    <form className="upload-form" onSubmit={send}>
      <label htmlFor="upload-file">Upload to Dashboard Transfers</label>
      <div className="form-row">
        <input id="upload-file" ref={picker} type="file" disabled={disabled || uploading}
          onChange={event => { setFile(event.target.files[0] ?? null); setNotice(null); }} required />
        <button disabled={disabled || uploading || !file}>Upload</button>
      </div>
      {listing && <p className="file-detail">Up to {fileSize(listing.limit_bytes)} per upload</p>}
      {uploading && <div className="upload-progress">
        <progress max={100} value={progress} aria-label="Upload progress" />
        <span>{progress === 100 ? 'Saving…' : `${progress}%`}</span>
      </div>}
      {notice && <p className={notice.error ? 'error' : undefined} role={notice.error ? 'alert' : 'status'}>{notice.message}</p>}
    </form>
    <div id="shared-files" hidden={!showSharedFiles}>
      <div className="section-heading">
        <h3>Shared files</h3>
        <button type="button" disabled={disabled || loading} onClick={refresh}>Refresh</button>
      </div>
      {listError && <p className="error" role="alert">{listError}</p>}
      {loading && !listing && <p role="status">Loading files…</p>}
      {listing?.files.length === 0 && !listError && <p>No files in Dashboard Transfers.</p>}
      {listing?.files.length > 0 && <ul className="action-list">
        {listing.files.map(item => <li className="action-row" key={item.name}>
          <div className="action-details">
            <span>{item.name}</span>
            <p className="file-detail">{fileSize(item.size)} · {new Date(item.modified_at).toLocaleString()}</p>
          </div>
          <a className="download-link" aria-label={`Download ${item.name}`} aria-disabled={disabled || undefined}
            href={disabled ? undefined : `/api/files/download?name=${encodeURIComponent(item.name)}`} download>Download</a>
        </li>)}
      </ul>}
    </div>
  </section>;
}

function OpenApps({ windows, desktopAvailable, disabled, pending, closeWindow, focusWindow }) {
  const [feedback, setFeedback] = useState(null);
  return <section className="panel actions wide-panel" aria-labelledby="open-apps-heading">
    <h2 id="open-apps-heading">Open apps</h2>
    {!desktopAvailable && <p>Sign in to GNOME on the laptop to see its open apps.</p>}
    {desktopAvailable && !windows && <p>The GNOME window extension is unavailable. After installing it, sign out of GNOME and back in on the laptop.</p>}
    {windows?.length === 0 && <p>No app windows are open.</p>}
    {windows?.length > 0 && <ul className="action-list">
      {windows.map(item => {
        const focusing = pending[`focus-${item.id}`];
        const closing = pending[`window-${item.id}`];
        const rowDisabled = disabled || focusing || closing;
        return <li className="action-row" key={item.id}>
          <div className="action-details">
            <span>{item.app}</span>
            {item.title && item.title !== item.app && <p>{item.title}</p>}
          </div>
          <div className="button-row window-actions">
            <button disabled={rowDisabled} aria-label={`Focus ${item.title || item.app}`}
              onClick={() => focusWindow(item.id, setFeedback)}>{focusing ? 'Focusing…' : 'Focus'}</button>
            <button disabled={rowDisabled || !item.can_close} aria-label={`Close ${item.title || item.app}`}
              onClick={() => closeWindow(item.id, setFeedback)}>{closing ? 'Closing…' : 'Close'}</button>
          </div>
        </li>;
      })}
    </ul>}
    {feedback && <p className={feedback.error ? 'error' : undefined}
      role={feedback.error ? 'alert' : 'status'}>{feedback.message}</p>}
  </section>;
}

function PowerDialog({ onDismiss, onConfirm, busy, error }) {
  const dialog = useRef(null);
  const [passphrase, setPassphrase] = useState('');
  useEffect(() => { dialog.current.showModal(); }, []);
  return <dialog ref={dialog} className="panel power-dialog" aria-labelledby="power-title"
    onCancel={event => { event.preventDefault(); if (!busy) onDismiss(); }}>
    <form onSubmit={event => { event.preventDefault(); onConfirm(passphrase); setPassphrase(''); }}>
      <h2 id="power-title">Power off the laptop?</h2>
      <p>Debian will shut down immediately after confirmation.</p>
      <label htmlFor="confirm-password">Re-enter your passphrase</label>
      <input id="confirm-password" name="password" type="password" autoComplete="current-password" value={passphrase}
        onChange={event => setPassphrase(event.target.value)} maxLength={256} required autoFocus />
      {error && <p className="error" role="alert">{error}</p>}
      <div className="button-row dialog-buttons">
        <button type="button" onClick={onDismiss} disabled={busy}>Cancel</button>
        <button className="danger-solid" disabled={busy}>{busy ? 'Requesting…' : 'Power off'}</button>
      </div>
    </form>
  </dialog>;
}

function Dashboard({ csrf, onSignOut }) {
  const [isPhone] = useState(isPhoneBrowser);
  const { state, connected, message, dismissMessage } = useDashboard(csrf, onSignOut, isPhone);
  const [pending, setPending] = useState({});
  const [feedback, setFeedback] = useState(null);
  const [runId, setRunId] = useState(null);
  const [powerOpen, setPowerOpen] = useState(false);
  const [powerError, setPowerError] = useState('');
  const [powerAccepted, setPowerAccepted] = useState(false);

  async function act(id, path, { body, message, onSuccess, report = setFeedback } = {}) {
    setPending(previous => ({ ...previous, [id]: true }));
    report(null);
    if (id === 'power') setPowerError('');
    try {
      const result = await request(path, { method: 'POST', csrf, body });
      onSuccess?.(result);
      if (message) report({ message });
    } catch (error) {
      if (id === 'power') setPowerError(error.message);
      else report({ message: error.message, error: true });
    } finally {
      setPending(previous => ({ ...previous, [id]: false }));
    }
  }

  const metrics = state?.metrics ?? [];
  const latest = metrics.at(-1);
  const run = state?.runs.find(item => item.id === runId) ?? state?.runs[0];
  const disabled = !connected || powerAccepted;
  const connection = powerAccepted ? 'Power-off requested' : connected ? 'Live' : state ? 'Reconnecting' : 'Connecting';
  return <>
    <header className="site-header"><div className="header-inner">
      <div className="brand"><span className="brand-icon" aria-hidden="true">⌘</span><span>Laptop Dashboard</span></div>
      <div className="button-row">
        <button disabled={pending.logout} onClick={() => act('logout', '/api/logout', { onSuccess: onSignOut })}>Sign out</button>
        <button disabled={disabled || !state?.desktop_available || pending.lock}
          onClick={() => act('lock', '/api/screen/lock', { message: 'Screen lock requested.' })}>
          {pending.lock ? 'Locking…' : 'Lock screen'}
        </button>
        <button className="danger" disabled={disabled} onClick={() => { setPowerError(''); setPowerOpen(true); }}>Power off</button>
      </div>
    </div></header>
    <main className="dashboard">
      <div className="overview-heading">
        <div><h1>System overview</h1><p>Debian laptop</p></div>
        <div className="overview-status">
          <Uptime seconds={state?.uptime_seconds} />
          <span className={`connection ${connected && !powerAccepted ? 'online' : ''}`} role="status">{connection}</span>
        </div>
      </div>
      {feedback && <p className={`feedback ${feedback.error ? 'error' : ''}`} role={feedback.error ? 'alert' : 'status'}>{feedback.message}</p>}
      {!connected && state && !powerAccepted && <p className="feedback" role="status">Showing the last readings. Controls resume when the laptop reconnects.</p>}
      <section className="metrics" aria-label="Resource usage">
        <Metric label="CPU usage" id="cpu" variant="mint" value={latest?.cpu} history={metrics} detail="All cores" />
        <Metric label="RAM usage" id="ram" variant="blue" value={latest?.ram} history={metrics}
          detail={latest ? `${gib(latest.ram_used)} of ${gib(latest.ram_total)}` : 'Waiting for readings'} />
        <Battery battery={state?.battery} />
      </section>
      <Processes processes={state?.processes} />
      {state && <div className="controls">
        <MessageComposer csrf={csrf} disabled={disabled} desktopAvailable={state.desktop_available} isPhone={isPhone} />
        <OpenApps windows={state.windows} desktopAvailable={state.desktop_available} disabled={disabled} pending={pending}
          focusWindow={(id, report) => act(`focus-${id}`, `/api/windows/${id}/focus`, {
            report, message: 'Window focus requested.',
          })}
          closeWindow={(id, report) => act(`window-${id}`, `/api/windows/${id}/close`, {
            report, message: 'Close requested. If the app asks you to save, respond on the laptop.',
          })} />
        <Shell disabled={disabled} openShell={(passphrase, signal) =>
          request('/api/shell/ticket', { method: 'POST', csrf, body: { passphrase }, signal })} />
        <section className="panel actions" aria-labelledby="commands-heading">
          <h2 id="commands-heading">Preset commands</h2>
          {state.catalog.commands.length === 0 && <p>No commands configured.</p>}
          {state.catalog.commands.map(command => <div className="action-row" key={command.id}>
            <span>{command.label}</span>
            <button disabled={disabled || pending[`command-${command.id}`]}
              onClick={() => act(`command-${command.id}`, `/api/commands/${command.id}/run`, { onSuccess: result => setRunId(result.id) })}>Run</button>
          </div>)}
          {run && <div className="output">
            <label htmlFor="run-select">Command output</label>
            <select id="run-select" value={run.id} onChange={event => setRunId(event.target.value)}>
              {state.runs.map(item => <option key={item.id} value={item.id}>
                {item.label} · {new Date(item.started_at).toLocaleTimeString()}
              </option>)}
            </select>
            <p>{statuses[run.status]}{run.exit_code !== null && ` · Exit ${run.exit_code}`}{run.truncated && ' · Showing output tail'}</p>
            <pre tabIndex={0}>{run.output || (run.status === 'running' ? 'Waiting for output…' : 'No output')}</pre>
          </div>}
        </section>
        <section className="panel actions" aria-labelledby="apps-heading">
          <h2 id="apps-heading">Desktop apps</h2>
          {!state.desktop_available && <p>Sign in to GNOME on the laptop to launch apps.</p>}
          {state.catalog.apps.length === 0 && <p>No apps configured.</p>}
          {state.catalog.apps.map(app => <div className="action-row" key={app.id}>
            <span>{app.label}</span>
            <button disabled={disabled || !state.desktop_available || pending[`app-${app.id}`]}
              onClick={() => act(`app-${app.id}`, `/api/apps/${app.id}/launch`, { message: `Launch requested for ${app.label}.` })}>Launch</button>
          </div>)}
          <OpenLink csrf={csrf} disabled={disabled || !state.desktop_available} />
        </section>
        <FileTransfers csrf={csrf} disabled={disabled} />
      </div>}
    </main>
    {message && <MessagePopup key={message.id} message={message} onDismiss={dismissMessage} />}
    {powerOpen && <PowerDialog busy={pending.power} error={powerError} onDismiss={() => setPowerOpen(false)}
      onConfirm={passphrase => act('power', '/api/poweroff', { body: { passphrase }, onSuccess: () => {
        setPowerAccepted(true);
        setPowerOpen(false);
      } })} />}
  </>;
}

function App() {
  const [session, setSession] = useState(undefined);
  const signOut = React.useCallback(() => setSession(null), []);
  useEffect(() => {
    const controller = new AbortController();
    request('/api/session', { signal: controller.signal }).then(result => setSession(result.csrf)).catch(error => {
      if (error.name !== 'AbortError') setSession(null);
    });
    return () => controller.abort();
  }, []);
  return session ? <Dashboard csrf={session} onSignOut={signOut} />
    : <SignIn initializing={session === undefined} onSignIn={setSession} />;
}

createRoot(document.getElementById('root')).render(<App />);
