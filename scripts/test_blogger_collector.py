import unittest
import tempfile
from pathlib import Path
from collect_blogger import canonical, parse_article, connect, import_legacy

class BloggerTests(unittest.TestCase):
    def test_comment_date_not_publication(self):
        html = '<title>测试_jl韭菜抄家</title><div class="article-data"><a data-user-id="7737030"></a>2026-09-19 14:09</div><div class="article-text p_coten">' + '测试正文'*30 + '</div><span class="pcyclspan">2026-09-20 09:30</span>'
        self.assertEqual(parse_article(html)[2], '2026-09-19 14:09:00+08:00')
    def test_login_rejected(self):
        with self.assertRaises(ValueError): parse_article('<title>登录</title>')
    def test_external_url_rejected(self):
        self.assertIsNone(canonical('https://evil.example/a/abc'))
    def test_import_dedup_no_inferred_time(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c=connect(p/'db')
            body='# 测试\n**原文链接**: https://www.tgb.cn/a/abc\n\n---\n'+'测试'*100
            (p/'one.md').write_text(body);(p/'two.md').write_text(body)
            (p/'report.md').write_text('自动报告 '+body.replace('**原文链接**:', '参考 '))
            import_legacy(c,[p]);import_legacy(c,[p])
            self.assertEqual(c.execute('SELECT count(*),published_at FROM articles').fetchone(),(1,None))

class VersionTests(unittest.TestCase):
    def test_versions_are_immutable_and_deduplicated(self):
        from collect_blogger import save_public
        with tempfile.TemporaryDirectory() as d:
            c=connect(Path(d))
            for body in ('old','old','new'):
                save_public(c,'https://www.tgb.cn/a/test','title',body,'2026-10-10T08:00:00+08:00',[])
            self.assertEqual(c.execute('SELECT count(*) FROM article_versions').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT body FROM articles').fetchone()[0],'new')

if __name__=='__main__': unittest.main()
