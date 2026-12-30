/* TokenMonitor 启动引导：旧版 Safari（如 iPad mini 2 / iOS 12）不支持 ?. / ?? 语法，
   特性检测后加载转译版 app.legacy.js；现代浏览器直接加载 app.js。 */
(function () {
  "use strict";
  var modern = true;
  try { new Function("return (a?.b ?? 0)"); } catch (e) { modern = false; }
  if (/[?&]legacy=1/.test(location.search)) modern = false;   // 调试：强制走转译版
  var src = document.currentScript && document.currentScript.src || "";
  var version = (src.match(/[?&]v=([^&]+)/) || [])[1] || "";
  var s = document.createElement("script");
  s.src = (modern ? "/app.js" : "/app.legacy.js") + "?v=" + version;
  document.body.appendChild(s);
})();
