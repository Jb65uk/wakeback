// First launch: create an account, log in, or try the demo.
import 'dart:async';

import 'package:flutter/material.dart';

import '../app_state.dart';
import '../auth/auth_api.dart';
import '../widgets/common.dart';
import 'guide_screen.dart';

class WelcomeScreen extends StatefulWidget {
  /// true when opened from Setup (there's something to go back to)
  final bool fromSetup;
  const WelcomeScreen({super.key, this.fromSetup = false});
  @override
  State<WelcomeScreen> createState() => _WelcomeScreenState();
}

enum _Page { welcome, login, signup, pending, forgot }

/// Waiting for whoever runs the server to approve a new account: asks every 20 s, for up to half an hour, and
/// signs in the moment the answer is yes. It lives outside the welcome screen so that "Try the demo meanwhile"
/// can leave that screen and "you'll be signed in automatically" still comes true.
class ApprovalWatch {
  ApprovalWatch._();
  static final ApprovalWatch instance = ApprovalWatch._();

  Timer? _timer;
  int _polls = 0;
  String _email = '', _pass = ''; // in memory only, and only while waiting
  Future<bool>? _asking;

  /// The welcome screen, while it's up: told the moment the account is approved and signed in.
  void Function(String name)? onApproved;

  /// With no welcome screen to tell (you're in the demo): the name just signed in as, for the home screen to say
  /// so once (it sets this back to null).
  final ValueNotifier<String?> approved = ValueNotifier(null);

  /// Half an hour went by without an answer: the regular asking has stopped ("Check now" still works).
  final ValueNotifier<bool> gaveUp = ValueNotifier(false);

  void start(String email, String pass) {
    stop();
    _email = email;
    _pass = pass;
    _timer = Timer.periodic(const Duration(seconds: 20), (t) {
      if (++_polls > 90) {
        t.cancel();
        _timer = null;
        gaveUp.value = true;
        return;
      }
      check().then((_) {}, onError: (Object _) {}); // quiet: offline now is fine, it asks again in 20 s
    });
  }

  /// Stop asking and forget who for.
  void stop() {
    _timer?.cancel();
    _timer = null;
    _polls = 0;
    _email = '';
    _pass = '';
    gaveUp.value = false;
  }

  /// Ask now. True if the account is approved (and this phone is now signed in). Throws if the server can't be asked.
  Future<bool> check() => _asking ??= _check().whenComplete(() {
        _asking = null;
      });

  Future<bool> _check() async {
    final email = _email, pass = _pass;
    if (email.isEmpty) return false;
    final r = await app.auth.checkApproved(email, pass);
    if (r == null) return false;
    if (_email != email) return false; // given up on (or another account asked for) while the answer was coming
    stop();
    await app.signedInAs(r.token!, r.user);
    final tell = onApproved;
    if (tell != null) {
      tell(r.user.name);
    } else {
      approved.value = r.user.name;
    }
    return true;
  }
}

class _WelcomeScreenState extends State<WelcomeScreen> {
  _Page _page = _Page.welcome;
  final _email = TextEditingController(), _name = TextEditingController(), _pass = TextEditingController();
  final _code = TextEditingController(), _newPass = TextEditingController();
  bool _asked = false; // forgot password: the admin has been asked for a code
  late final _server = TextEditingController(text: app.serverUrl);
  bool _busy = false, _showServer = false, _hide = true;
  String? _err;
  bool _watching = false; // this screen set the approval watch going
  bool _keepWatching = false; // leaving for the demo while waiting for approval: the asking carries on

  ApprovalWatch get _watch => ApprovalWatch.instance;

  @override
  void initState() {
    super.initState();
    _watch.onApproved = _approved;
    _watch.gaveUp.addListener(_onGaveUp);
  }

  @override
  void dispose() {
    _watch.gaveUp.removeListener(_onGaveUp);
    if (_watch.onApproved == _approved) _watch.onApproved = null;
    if (_watching && !_keepWatching) _watch.stop();
    for (final c in [_email, _name, _pass, _server, _code, _newPass]) {
      c.dispose();
    }
    super.dispose();
  }

  void _onGaveUp() {
    if (mounted && _watch.gaveUp.value) setState(() => _err = 'Still waiting — try again later');
  }

  /// The account was approved and this phone is signed in.
  Future<void> _approved(String name) async {
    if (!mounted) return;
    toast(context, 'Approved! Welcome aboard, $name');
    await _done();
  }

  void _go(_Page p) {
    if (p != _Page.pending && _watching) {
      _watch.stop(); // stepped back from the waiting page: stop asking
      _watching = false;
    }
    setState(() {
      _page = p;
      _err = null;
    });
  }

  Future<void> _done() async {
    await app.setWelcomed();
    if (!mounted) return;
    if (widget.fromSetup) {
      Navigator.of(context).pop(true);
    } else {
      Navigator.of(context).pushReplacementNamed('/home');
    }
  }

  Future<void> _submit() async {
    app.serverUrl = _server.text;
    _server.text = app.serverUrl;
    final email = _email.text.trim(), pw = _pass.text;
    setState(() {
      _busy = true;
      _err = null;
    });
    try {
      final api = app.auth;
      final r = _page == _Page.signup ? await api.signup(email, _name.text.trim(), pw) : await api.login(email, pw);
      if (r.pending) {
        _go(_Page.pending);
        _startPolling();
      } else {
        _watch.stop(); // signed in: an earlier wait for approval (left running behind the demo) is over
        await app.signedInAs(r.token!, r.user);
        if (mounted) toast(context, _page == _Page.signup ? 'Welcome aboard, ${r.user.name}' : 'Signed in as ${r.user.name}');
        await _done();
      }
    } on AuthException catch (e) {
      // a pending account trying to log in
      if (e.status == 403 && e.message.contains('approved')) {
        _go(_Page.pending);
        _startPolling();
      } else {
        setState(() => _err = e.message);
      }
    } catch (e) {
      if (mounted) setState(() => _err = friendly(e));
    }
    if (mounted) setState(() => _busy = false);
  }

  /// Forgot password, step 1: ask the admin for a code.
  Future<void> _askReset() async {
    app.serverUrl = _server.text;
    setState(() {
      _busy = true;
      _err = null;
    });
    try {
      await app.auth.forgotPassword(_email.text.trim());
      if (mounted) setState(() => _asked = true);
    } catch (e) {
      if (mounted) setState(() => _err = friendly(e));
    }
    if (mounted) setState(() => _busy = false);
  }

  /// Step 2: the code from the admin and a new password, then straight in.
  Future<void> _useReset() async {
    final email = _email.text.trim(), pw = _newPass.text;
    setState(() {
      _busy = true;
      _err = null;
    });
    try {
      final api = app.auth;
      await api.resetPassword(email, _code.text, pw);
      final r = await api.login(email, pw);
      if (r.pending) {
        _pass.text = pw;
        _go(_Page.pending);
        _startPolling();
      } else {
        _watch.stop();
        await app.signedInAs(r.token!, r.user);
        if (mounted) toast(context, 'Password changed. Signed in as ${r.user.name}');
        await _done();
      }
    } catch (e) {
      if (mounted) setState(() => _err = friendly(e));
    }
    if (mounted) setState(() => _busy = false);
  }

  /// Ask every 20 s whether the admin has approved the account, for up to half an hour (see [ApprovalWatch]).
  void _startPolling() {
    _watching = true;
    _watch.start(_email.text.trim(), _pass.text);
  }

  /// "Check now": ask this minute. A yes signs in and moves on through [_approved].
  Future<void> _checkApproved() async {
    try {
      final ok = await _watch.check();
      if (!ok && mounted) toast(context, 'Not approved yet');
    } catch (e) {
      if (mounted) toast(context, friendly(e), error: true);
    }
  }

  Future<void> _tryDemo() async {
    // from the waiting page, the asking carries on behind the demo: once approved you're signed in there and then
    _keepWatching = _page == _Page.pending;
    await app.setDemoMode(true);
    await _done();
  }

  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context);
    // Android's back button does what the arrow at the top does: from log in / sign up / waiting it steps back to
    // the welcome page, rather than closing the app (on first run there is nothing under this screen).
    return PopScope(
      canPop: _page == _Page.welcome,
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop) _go(_page == _Page.forgot ? _Page.login : _Page.welcome);
      },
      child: Scaffold(
        appBar: widget.fromSetup || _page != _Page.welcome
            ? AppBar(
                leading: BackButton(
                    onPressed: () => _page == _Page.welcome
                        ? Navigator.of(context).pop()
                        : _go(_page == _Page.forgot ? _Page.login : _Page.welcome)))
            : null,
        body: SafeArea(
          child: Center(
            child: SingleChildScrollView(
              padding: const EdgeInsets.all(24),
              child: ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 420),
                child: switch (_page) {
                  _Page.welcome => _welcome(t),
                  _Page.login || _Page.signup => _form(t),
                  _Page.pending => _pending(t),
                  _Page.forgot => _forgot(t),
                },
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _logo(ThemeData t) => Column(children: [
        Icon(Icons.sailing, size: 64, color: t.colorScheme.primary),
        const SizedBox(height: 8),
        RichText(
          text: TextSpan(style: t.textTheme.displaySmall?.copyWith(fontWeight: FontWeight.w800, color: t.colorScheme.onSurface), children: [
            const TextSpan(text: 'Wake'),
            TextSpan(text: 'Back', style: TextStyle(color: t.colorScheme.primary)),
          ]),
        ),
      ]);

  Widget _welcome(ThemeData t) => Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        _logo(t),
        const SizedBox(height: 8),
        Text('Record your sailing, replay your races, and share them with friends.',
            textAlign: TextAlign.center, style: t.textTheme.bodyLarge?.copyWith(color: t.colorScheme.onSurfaceVariant)),
        const SizedBox(height: 32),
        FilledButton(onPressed: () => _go(_Page.signup), style: FilledButton.styleFrom(padding: const EdgeInsets.all(16)), child: const Text('Create account')),
        const SizedBox(height: 10),
        FilledButton.tonal(onPressed: () => _go(_Page.login), style: FilledButton.styleFrom(padding: const EdgeInsets.all(16)), child: const Text('Log in')),
        const SizedBox(height: 24),
        OutlinedButton.icon(onPressed: _tryDemo, icon: const Icon(Icons.science_outlined), label: const Text('Try the demo')),
        const SizedBox(height: 6),
        Text('Pretend pucks and a demo race, kept apart from your own sails. Leave it any time from the You tab.',
            textAlign: TextAlign.center, style: t.textTheme.bodySmall?.copyWith(color: t.colorScheme.onSurfaceVariant)),
        if (!widget.fromSetup) ...[
          const SizedBox(height: 24),
          TextButton(onPressed: _done, child: Text('Use without an account (just this phone and your pucks)', style: t.textTheme.bodySmall, textAlign: TextAlign.center)),
        ],
        TextButton.icon(
          onPressed: () => Navigator.push(context, MaterialPageRoute<void>(builder: (_) => const GuideScreen())),
          icon: const Icon(Icons.menu_book_outlined, size: 18),
          label: const Text('How it works'),
        ),
      ]);

  Widget _form(ThemeData t) {
    final signup = _page == _Page.signup;
    return Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
      _logo(t),
      const SizedBox(height: 20),
      Text(signup ? 'Create your account' : 'Log in', style: t.textTheme.headlineSmall, textAlign: TextAlign.center),
      const SizedBox(height: 16),
      if (signup)
        TextField(
          controller: _name,
          textCapitalization: TextCapitalization.words,
          decoration: const InputDecoration(labelText: 'Your name', hintText: 'as your mates know you', prefixIcon: Icon(Icons.person_outline)),
        ),
      if (signup) const SizedBox(height: 10),
      TextField(
        controller: _email,
        keyboardType: TextInputType.emailAddress,
        autocorrect: false,
        decoration: const InputDecoration(labelText: 'Email', prefixIcon: Icon(Icons.alternate_email)),
      ),
      const SizedBox(height: 10),
      TextField(
        controller: _pass,
        obscureText: _hide,
        decoration: InputDecoration(
          labelText: 'Password',
          helperText: signup ? 'At least 8 characters' : null,
          prefixIcon: const Icon(Icons.key),
          suffixIcon: IconButton(icon: Icon(_hide ? Icons.visibility_off : Icons.visibility), onPressed: () => setState(() => _hide = !_hide)),
        ),
        onSubmitted: (_) => _busy ? null : _submit(),
      ),
      if (_err != null) ...[
        const SizedBox(height: 10),
        Text(_err!, style: TextStyle(color: t.colorScheme.error, fontWeight: FontWeight.w600)),
      ],
      const SizedBox(height: 16),
      FilledButton(
        onPressed: _busy ? null : _submit,
        style: FilledButton.styleFrom(padding: const EdgeInsets.all(16)),
        child: _busy ? const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2)) : Text(signup ? 'Create account' : 'Log in'),
      ),
      const SizedBox(height: 8),
      if (!signup)
        TextButton(
          onPressed: () {
            _asked = false;
            _code.clear();
            _newPass.clear();
            _go(_Page.forgot);
          },
          child: const Text('Forgot your password?'),
        ),
      TextButton(onPressed: () => _go(signup ? _Page.login : _Page.signup), child: Text(signup ? 'Already have an account? Log in' : 'New here? Create an account')),
      const SizedBox(height: 8),
      TextButton(
        onPressed: () => setState(() => _showServer = !_showServer),
        child: Text('Advanced', style: t.textTheme.bodySmall?.copyWith(color: t.colorScheme.onSurfaceVariant)),
      ),
      if (_showServer)
        TextField(
          controller: _server,
          keyboardType: TextInputType.url,
          autocorrect: false,
          decoration: const InputDecoration(labelText: 'Server', helperText: 'Your own WakeBack server, if not the usual one', prefixIcon: Icon(Icons.dns_outlined)),
        ),
    ]);
  }

  /// Forgot password. There's no email service, so the reset code comes from the admin: ask here, they
  /// pass you a code, you type it in with a new password.
  Widget _forgot(ThemeData t) => Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        _logo(t),
        const SizedBox(height: 20),
        Text('Reset your password', style: t.textTheme.headlineSmall, textAlign: TextAlign.center),
        const SizedBox(height: 8),
        Text(
          _asked
              ? 'Asked. Whoever runs your WakeBack server will send you a reset code. Type it in below with a new password.'
              : 'Put in your email and we\'ll ask whoever runs your WakeBack server for a reset code.',
          textAlign: TextAlign.center,
          style: t.textTheme.bodyMedium?.copyWith(color: t.colorScheme.onSurfaceVariant),
        ),
        const SizedBox(height: 16),
        TextField(
          controller: _email,
          keyboardType: TextInputType.emailAddress,
          autocorrect: false,
          decoration: const InputDecoration(labelText: 'Email', prefixIcon: Icon(Icons.alternate_email)),
        ),
        if (_asked) ...[
          const SizedBox(height: 10),
          TextField(
            controller: _code,
            autocorrect: false,
            textCapitalization: TextCapitalization.characters,
            decoration: const InputDecoration(labelText: 'Reset code', hintText: 'ABCD-EFGH', prefixIcon: Icon(Icons.pin_outlined)),
          ),
          const SizedBox(height: 10),
          TextField(
            controller: _newPass,
            obscureText: _hide,
            decoration: InputDecoration(
              labelText: 'New password',
              helperText: 'At least 8 characters',
              prefixIcon: const Icon(Icons.key),
              suffixIcon: IconButton(icon: Icon(_hide ? Icons.visibility_off : Icons.visibility), onPressed: () => setState(() => _hide = !_hide)),
            ),
            onSubmitted: (_) => _busy ? null : _useReset(),
          ),
        ],
        if (_err != null) ...[
          const SizedBox(height: 10),
          Text(_err!, style: TextStyle(color: t.colorScheme.error, fontWeight: FontWeight.w600)),
        ],
        const SizedBox(height: 16),
        FilledButton(
          onPressed: _busy ? null : (_asked ? _useReset : _askReset),
          style: FilledButton.styleFrom(padding: const EdgeInsets.all(16)),
          child: _busy
              ? const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2))
              : Text(_asked ? 'Set new password' : 'Ask for a reset code'),
        ),
        const SizedBox(height: 8),
        TextButton(
          onPressed: _busy ? null : () => setState(() { _asked = !_asked; _err = null; }),
          child: Text(_asked ? 'Ask for a code again' : 'I already have a code'),
        ),
      ]);

  Widget _pending(ThemeData t) => Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        _logo(t),
        const SizedBox(height: 20),
        Icon(Icons.hourglass_top, size: 40, color: t.colorScheme.primary),
        const SizedBox(height: 12),
        Text('Waiting for approval', style: t.textTheme.headlineSmall, textAlign: TextAlign.center),
        const SizedBox(height: 8),
        Text('Your account (${_email.text.trim()}) has been requested. Once it\'s approved you\'ll be signed in automatically; '
            'WakeBack checks every 20 seconds, and keeps checking while you try the demo (as long as the app stays open).',
            textAlign: TextAlign.center, style: t.textTheme.bodyMedium?.copyWith(color: t.colorScheme.onSurfaceVariant)),
        if (_err != null) ...[
          const SizedBox(height: 10),
          Text(_err!, textAlign: TextAlign.center, style: TextStyle(color: t.colorScheme.error, fontWeight: FontWeight.w600)),
        ],
        const SizedBox(height: 20),
        FilledButton.tonal(onPressed: () => _checkApproved(), child: const Text('Check now')),
        const SizedBox(height: 8),
        OutlinedButton.icon(onPressed: _tryDemo, icon: const Icon(Icons.science_outlined), label: const Text('Try the demo meanwhile')),
      ]);
}
