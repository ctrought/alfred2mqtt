// Frida script: read each lock's decoded key material from the live Alfred app.
//
// The cloud stores password1/password2 as base64 strings; ExtKdsLock's getters
// decode them to the raw byte[] the BLE layer uses (password1 = 12 bytes = key
// A, password2 = 4 bytes = key B, systemId = 8 bytes). This reads those byte[]
// straight off the heap, so nothing has to connect over Bluetooth.
//
// Use with Frida 16.x (Frida 17 removed the global `Java` bridge). See
// tools/extract_keys_frida.py for the runner that writes devices.json.
'use strict';

function hexBytes(v) {
  if (v == null) return null;
  var o = '';
  for (var i = 0; i < v.length; i++) o += ((v[i] & 0xff).toString(16).padStart(2, '0'));
  return o;
}

rpc.exports = {
  grab: function () {
    var out = [];
    Java.perform(function () {
      Java.choose('com.alfred.home.model.KdsLock', {
        onMatch: function (lock) {
          try {
            var ext = lock.getExt();
            out.push({
              lock_id: lock.getDid() ? lock.getDid().toString() : null,
              device_id: lock.getDeviceID() ? lock.getDeviceID().toString() : null,
              name: ext && ext.getName() ? ext.getName().toString() : null,
              model: lock.getModel() ? lock.getModel().toString() : null,
              mac: lock.getMac() ? lock.getMac().toString() : null,
              key: ext ? hexBytes(ext.getPassword1()) : null,        // key A (12B)
              password2: ext ? hexBytes(ext.getPassword2()) : null,  // key B (4B)
              system_id: ext ? hexBytes(ext.getSystemID()) : null,   // 8B
              bridge_id: lock.getMasterID() ? lock.getMasterID().toString() : null
            });
          } catch (e) { out.push({ error: String(e) }); }
        },
        onComplete: function () { send(out); }
      });
    });
  }
};
