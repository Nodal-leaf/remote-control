import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';

const FRAME_LIMIT = 4096;
const INPUT_BUFFER_LIMIT = 128 * 1024;
const keys = [
  ['Esc', 'Escape', '\x1b'], ['Tab', 'Tab', '\t'],
  ['↑', 'Up arrow', 'A'], ['↓', 'Down arrow', 'B'], ['←', 'Left arrow', 'D'], ['→', 'Right arrow', 'C'],
  ['Enter', 'Enter', '\r'],
];

function controlInput(data) {
  const cursorKey = /^\x1b(?:\[|O)([A-DFH])$/.exec(data);
  if (cursorKey) return `\x1b[1;5${cursorKey[1]}`;
  if (data.length !== 1) return null;
  // ASCII @ through _ and lowercase letters map to control bytes via their low five bits.
  if (/^[@-_a-z]$/.test(data)) return String.fromCharCode(data.charCodeAt(0) & 0x1f);
  if (data === ' ') return '\x00';
  if (data === '?') return '\x7f';
  if (data === '\x7f') return '\b';
  return data;
}

function ShellSession({ ticket, onClose }) {
  const dialog = useRef(null);
  const screen = useRef(null);
  const terminal = useRef(null);
  const controlArmed = useRef(false);
  const [controlPressed, setControlPressed] = useState(false);
  const [ready, setReady] = useState(false);
  const [status, setStatus] = useState('Connecting…');
  const [inputError, setInputError] = useState('');
  const setControl = useCallback(armed => {
    controlArmed.current = armed;
    setControlPressed(armed);
  }, []);

  useEffect(() => {
    const panel = dialog.current;
    const host = screen.current;
    panel.showModal();
    const term = new Terminal({
      disableStdin: true,
      fontSize: 14,
      scrollback: 1000,
      theme: { background: '#10181a', foreground: '#eaf1f1', cursor: '#75e0b7' },
      linkHandler: { activate: () => {} },
    });
    terminal.current = term;
    term.parser.registerOscHandler(52, () => true);
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host);

    function fitScreen() {
      const dimensions = fit.proposeDimensions();
      if (dimensions) term.resize(Math.min(500, dimensions.cols), Math.min(200, dimensions.rows));
    }

    const viewport = window.visualViewport;
    function updateViewport() {
      if (viewport) {
        panel.style.setProperty('--shell-viewport-height', `${viewport.height}px`);
        panel.style.setProperty('--shell-viewport-top', `${viewport.offsetTop}px`);
      }
      fitScreen();
    }
    updateViewport();
    const observer = new ResizeObserver(fitScreen);
    observer.observe(host);
    viewport?.addEventListener('resize', updateViewport);
    viewport?.addEventListener('scroll', updateViewport);

    const url = new URL('/ws/shell', window.location.href);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(url);
    socket.binaryType = 'arraybuffer';
    let active = false;
    let exited = false;
    const encoder = new TextEncoder();
    const sendSize = ({ cols, rows }) => {
      if (active && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'resize', cols, rows }));
    };
    term.onResize(sendSize);
    term.onData(data => {
      if (!active || socket.readyState !== WebSocket.OPEN) return;
      const modifiedInput = controlArmed.current ? controlInput(data) : null;
      if (modifiedInput !== null) setControl(false);
      const bytes = encoder.encode(modifiedInput ?? data);
      if (socket.bufferedAmount + bytes.byteLength > INPUT_BUFFER_LIMIT) {
        setInputError('Input is too large or the connection is busy. Try a smaller paste.');
        return;
      }
      setInputError('');
      for (let offset = 0; offset < bytes.byteLength; offset += FRAME_LIMIT) {
        socket.send(bytes.subarray(offset, offset + FRAME_LIMIT));
      }
    });
    socket.onopen = () => socket.send(JSON.stringify({ ticket, cols: term.cols, rows: term.rows }));
    socket.onmessage = ({ data }) => {
      if (typeof data !== 'string') {
        term.write(new Uint8Array(data), () => {
          if (socket.readyState === WebSocket.OPEN) socket.send('ack');
        });
        return;
      }
      const event = JSON.parse(data);
      if (event.type === 'ready') {
        active = true;
        term.options.disableStdin = false;
        sendSize(term);
        setReady(true);
        setStatus('Connected');
      }
      if (event.type === 'exit') {
        exited = true;
        setStatus(`Shell exited (${event.code}).`);
      }
    };
    socket.onclose = event => {
      active = false;
      term.options.disableStdin = true;
      setControl(false);
      setReady(false);
      if (!exited) setStatus(event.reason || 'Shell disconnected. Close it to open a new session.');
    };
    const closeConnection = () => socket.close();
    window.addEventListener('pagehide', closeConnection);
    return () => {
      window.removeEventListener('pagehide', closeConnection);
      viewport?.removeEventListener('resize', updateViewport);
      viewport?.removeEventListener('scroll', updateViewport);
      observer.disconnect();
      socket.onopen = socket.onmessage = socket.onclose = null;
      closeConnection();
      terminal.current = null;
      term.dispose();
      panel.close();
    };
  }, [ticket, setControl]);

  function sendKey(key) {
    const term = terminal.current;
    if (!term) return;
    const cursorPrefix = term.modes.applicationCursorKeysMode ? '\x1bO' : '\x1b[';
    term.input(/^[ABCD]$/.test(key) ? cursorPrefix + key : key);
  }

  async function paste() {
    const term = terminal.current;
    if (!term) return;
    setControl(false);
    try {
      const text = await navigator.clipboard.readText();
      if (terminal.current === term && !term.options.disableStdin) {
        setControl(false);
        term.paste(text);
      }
    } catch {
      setInputError('Clipboard access was unavailable. Use Paste from your keyboard.');
    }
  }

  return <dialog ref={dialog} className="panel shell-dialog" aria-labelledby="shell-session-title"
    onCancel={event => { event.preventDefault(); onClose(); }}>
    <div className="shell-heading">
      <div><h2 id="shell-session-title">Shell</h2><p role="status">{status}</p></div>
      <button type="button" onClick={onClose} autoFocus>Close shell</button>
    </div>
    <div className="shell-tools" aria-label="Terminal controls">
      <button type="button" disabled={!ready} onClick={() => terminal.current?.focus()}>Keyboard</button>
      <button type="button" disabled={!ready} aria-pressed={controlPressed}
        onPointerDown={event => event.preventDefault()} onClick={() => {
          setControl(!controlArmed.current);
          terminal.current?.focus();
        }}>Ctrl</button>
      <button type="button" disabled={!ready} onClick={paste}>Paste</button>
      {keys.map(([label, name, key]) => <button key={name} type="button" disabled={!ready} aria-label={name}
        onPointerDown={event => event.preventDefault()} onClick={() => sendKey(key)}>{label}</button>)}
    </div>
    {inputError && <p className="error" role="alert">{inputError}</p>}
    <div ref={screen} className="shell-screen" aria-label="Laptop terminal" onPasteCapture={() => setControl(false)} />
  </dialog>;
}

export default function Shell({ disabled, openShell }) {
  const [confirming, setConfirming] = useState(false);
  const [passphrase, setPassphrase] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [ticket, setTicket] = useState(null);
  const pending = useRef(null);
  const openButton = useRef(null);
  useEffect(() => () => pending.current?.abort(), []);

  async function submit(event) {
    event.preventDefault();
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError('');
    setPassphrase('');
    try {
      const result = await openShell(passphrase, controller.signal);
      if (!controller.signal.aborted) {
        setConfirming(false);
        setTicket(result.ticket);
      }
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure.message);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <section className="panel actions wide-panel" aria-labelledby="shell-heading">
    <div className="section-heading shell-panel-heading">
      <h2 id="shell-heading">Shell</h2>
      <button ref={openButton} type="button" disabled={disabled || confirming || !!ticket}
        onClick={() => { setError(''); setConfirming(true); }}>Open shell</button>
    </div>
    {confirming && <form onSubmit={submit}>
      <label htmlFor="shell-passphrase">Re-enter your dashboard passphrase</label>
      <input id="shell-passphrase" name="password" type="password" autoComplete="current-password"
        maxLength={256} value={passphrase} onChange={event => setPassphrase(event.target.value)} required autoFocus />
      {error && <p className="error" role="alert">{error}</p>}
      <div className="button-row dialog-buttons">
        <button type="button" disabled={busy} onClick={() => {
          setPassphrase('');
          setConfirming(false);
        }}>Cancel</button>
        <button disabled={disabled || busy}>{busy ? 'Opening…' : 'Connect'}</button>
      </div>
    </form>}
    {ticket && <ShellSession ticket={ticket} onClose={() => {
      setTicket(null);
      window.requestAnimationFrame(() => openButton.current?.focus());
    }} />}
  </section>;
}
