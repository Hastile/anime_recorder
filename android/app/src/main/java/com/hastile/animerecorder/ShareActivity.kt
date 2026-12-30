package com.hastile.animerecorder

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import android.widget.Toast

/**
 * 폰 브라우저에서 "공유 → PC에서 녹화"를 누르면 호출된다.
 * 공유된 주소를 들고 마지막으로 쓴 PC의 녹화 화면을 연다 (주소, 제목이 미리 채워짐).
 */
class ShareActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val text = intent.getStringExtra(Intent.EXTRA_TEXT).orEmpty()
        val subject = intent.getStringExtra(Intent.EXTRA_SUBJECT).orEmpty()
        // 공유 텍스트에도 LRM 등 보이지 않는 문자가 섞일 수 있다 (공백은 구분자라 유지).
        val cleaned = text.replace(Regex("[\\u0000-\\u0008\\u000B\\u000C\\u000E-\\u001F\\u007F\\u00AD\\u200B-\\u200F\\u202A-\\u202E\\u2060-\\u2064\\u2066-\\u206F\\uFEFF]"), "")
        val url = Regex("""https?://\S+""").find(cleaned)?.value

        val store = HostStore(this)
        val host = store.get(store.lastHostId)
        when {
            url == null -> Toast.makeText(this, "공유된 내용에서 주소를 찾지 못했습니다", Toast.LENGTH_LONG).show()
            host == null -> {
                Toast.makeText(this, "먼저 앱에서 PC를 연결하세요", Toast.LENGTH_LONG).show()
                startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
            else -> startActivity(
                Intent(this, ControlActivity::class.java)
                    .putExtra(ControlActivity.EXTRA_HOST, host.id)
                    .putExtra(ControlActivity.EXTRA_SHARE_URL, url)
                    .putExtra(ControlActivity.EXTRA_SHARE_TITLE, subject.ifBlank { text.replace(url, "").trim() })
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP),
            )
        }
        finish()
    }
}
