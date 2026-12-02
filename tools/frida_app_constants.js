// Read the app-wide constants the cloud client needs from the running Alfred app.
// Currently one: JNIUtils.getCryptoKey(), the Blowfish key that unwraps the cloud's
// base64 password1/password2. It is the same for every user (an app constant, not
// a login), and reading it makes no network call.
rpc.exports = {
  dump: function () {
    var out = {};
    Java.perform(function () {
      var J = Java.use('com.alfred.jni.JNIUtils');
      var k = J.getCryptoKey();
      var hex = '';
      for (var i = 0; i < k.length; i++) hex += ('0' + (k[i] & 0xff).toString(16)).slice(-2);
      out.crypto_key = hex;
    });
    return out;
  },
  // Encrypt a probe string with the app's own B0.b.u (Blowfish/ECB/PKCS5 -> base64)
  // so the Python side can prove it decrypts with the recovered key.
  probe: function (s) {
    var out = null;
    Java.perform(function () {
      out = Java.use('B0.b').u(s);
    });
    return out;
  },
};
