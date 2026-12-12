import unittest

import quark_auto_save


class _Share:
    def __init__(self, listing):
        self.listing = listing

    def get_detail(self, pwd_id, stoken, pdir_fid):
        return {"list": self.listing.get(str(pdir_fid), [])}


class QuarkShareTreeTest(unittest.TestCase):
    def test_nested_folders_keep_relative_path(self):
        account = _Share({
            "folder-a": [
                {"fid": "f1", "file_name": "a.mkv", "dir": False, "size": 1, "share_fid_token": "t1"},
                {"fid": "sub", "file_name": "字幕", "dir": True},
            ],
            "sub": [
                {"fid": "f2", "file_name": "a.ass", "dir": False, "size": 2, "share_fid_token": "t2"},
            ],
        })
        files = quark_auto_save._collect_quark_folder_tree(
            account, "pwd", "token",
            [{"fid": "folder-a", "file_name": "1080P", "dir": True}],
            "https://pan.quark.cn/s/abc",
            "",
        )
        paths = {(item["context_name"], item["file_name"]) for item in files}
        self.assertEqual(paths, {("1080P", "a.mkv"), ("1080P/字幕", "a.ass")})


if __name__ == "__main__":
    unittest.main()
