from __future__ import annotations

import io
import time
import warnings
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

import anyio
import curl_cffi.requests as requests
from ndgr_client import XMLCompatibleComment
from pydantic import BaseModel, TypeAdapter
from rich import print
from rich.rule import Rule
from rich.style import Style

from jkcommentcrawler import __version__


class NXClient:
    """
    NX-Jikkyo メッセージサーバーのクライアント実装
    NX-Jikkyo の WebSocket API は 2024/06/08 以前のニコニコ生放送の API 仕様と互換性がある
    このクラスの設計は意図的に NDGRClient クラスに似せてある
    ref: https://github.com/tsukumijima/NX-Jikkyo
    ref: https://github.com/tsukumijima/NDGRClient
    """

    # NX-Jikkyo 通信時の User-Agent
    USER_AGENT = f'JKCommentCrawler/{__version__}'

    # NX-Jikkyo API リクエストのタイムアウト (curl-cffi のタプル指定により接続上限 10 秒 / リクエスト全体上限 40 秒)
    ## 経路寸断やサーバー停止時の接続待ちを 10 秒で切り上げつつ、大規模スレッドの応答受信には余裕を持たせる
    REQUEST_TIMEOUT: tuple[float, float] = (10.0, 30.0)

    # NX-Jikkyo で運用されているニコニコ実況チャンネル ID のリスト (2024/08/15 時点)
    JIKKYO_CHANNEL_ID_LIST: list[str] = [
        'jk1',
        'jk2',
        'jk4',
        'jk5',
        'jk6',
        'jk7',
        'jk8',
        'jk9',
        'jk10',
        'jk11',
        'jk12',
        'jk13',
        'jk14',
        'jk101',
        'jk103',
        'jk141',
        'jk151',
        'jk161',
        'jk171',
        'jk181',
        'jk191',
        'jk192',
        'jk193',
        'jk200',
        'jk201',
        'jk211',
        'jk222',
        'jk236',
        'jk252',
        'jk260',
        'jk263',
        'jk265',
        'jk333',
        'jk991',
        'jk992',
    ]

    def __init__(
        self,
        thread_id: int,
        verbose: bool = False,
        console_output: bool = False,
        log_path: Path | anyio.Path | None = None,
    ) -> None:
        """
        NXClient のコンストラクタ

        Args:
            thread_id (int): NX-Jikkyo のスレッド ID
            verbose (bool, default=False): 詳細な動作ログを出力するかどうか
            console_output (bool, default=False): 動作ログをコンソールに出力するかどうか
            log_path (Path | anyio.Path | None, default=None): 動作ログをファイルに出力する場合のパス (show_log と併用可能)
        """

        self.thread_id = thread_id
        self.verbose = verbose
        self.show_log = console_output
        # pathlib.Path が渡された場合は anyio.Path に変換して保持する
        self.log_path: anyio.Path | None = anyio.Path(log_path) if isinstance(log_path, Path) else log_path

        # NX-Jikkyo との通信は HTTP/1.1 に固定する
        ## HTTP/2 では curl-cffi 0.16.x 以降と Caddy (Golang 製 HTTP サーバー) の組み合わせ問題により、1MiB を超えるレスポンスの受信が途中で止まる問題があるため
        ## HTTP/2 が HTTP/1.1 より桁違いに複雑なことが原因のひとつなので、NX-Jikkyo 宛には HTTP/1.1 に固定することで回避する
        self.http_client = requests.AsyncSession(headers={'User-Agent': self.USER_AGENT}, http_version='v1')

        # close() が呼び出されたかどうかを追跡するフラグ
        ## 複数回 close() が呼び出されても安全に動作するようにするために使用する
        self._is_closed: bool = False

    async def __aenter__(self) -> NXClient:
        """
        非同期コンテキストマネージャーのエントリポイント。
        NXClient インスタンス自身を返す。

        Returns:
            NXClient: NXClient インスタンス自身
        """

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """
        非同期コンテキストマネージャーの終了処理。
        内部の HTTP クライアントのリソースを解放する。
        """

        await self.close()

    @classmethod
    async def getThreadIDsOnDate(cls, jikkyo_channel_id: str, date: date) -> list[int]:
        """
        指定した日付に少なくとも一部が放送されている/放送された NX-Jikkyo スレッドの ID を取得する

        Args:
            jikkyo_channel_id (str): ニコニコ実況互換のチャンネル ID
            date (date): NX-Jikkyo のスレッド (通常毎日 04:00 ~ 翌日 04:00) を取得する日付

        Returns:
            list[int]: 指定した日付に少なくとも一部が放送されている/放送された NX-Jikkyo スレッドの ID のリスト (放送開始日時昇順)

        Raises:
            ValueError: ニコニコ実況互換のチャンネル ID が指定されていない場合
            curl_cffi.requests.exceptions.HTTPError: NX-Jikkyo API へのリクエストに失敗した場合
        """

        if jikkyo_channel_id.startswith('jk') is False:
            raise ValueError(f'Invalid jikkyo_channel_id: {jikkyo_channel_id}')

        class ThreadInfo(BaseModel):
            id: int
            start_at: datetime
            end_at: datetime
            title: str
            description: str
            status: str

        # クラスメソッドから self.http_client にはアクセスできないため、新しい AsyncSession を作成している
        async with requests.AsyncSession(headers={'User-Agent': cls.USER_AGENT}, http_version='v1') as client:
            # スレッド情報取得 API にリクエスト
            ## 接続タイムアウトと読み取りタイムアウトを分け、経路寸断時は早期に切り上げつつ重い応答は待機する
            url = f'https://nx-jikkyo.tsukumijima.net/api/v1/channels/{jikkyo_channel_id}/threads'
            print(f'[{datetime.now().isoformat(timespec="seconds")}] GET {url} (HTTP/1.1)')
            started_at = time.monotonic()
            response = await client.get(url, timeout=cls.REQUEST_TIMEOUT)
            print(
                f'NX-Jikkyo response: HTTP status {response.status_code} {len(response.content or b"")} bytes, '
                f'elapsed {time.monotonic() - started_at:.2f}s'
            )
            response.raise_for_status()
            threads = TypeAdapter(list[ThreadInfo]).validate_json(response.content or b'')

        # 指定された日付に放送されているスレッドをフィルタリングし、その ID をリストで返す
        threads = [thread for thread in threads if thread.start_at.date() <= date <= thread.end_at.date()]

        # ID を放送開始日時が早い順に並べ替えてから返す
        threads.sort(key=lambda x: x.start_at)
        return [thread.id for thread in threads]

    async def downloadBackwardComments(self, ignore_nicolive_comments: bool = True) -> list[XMLCompatibleComment]:
        """
        NX-Jikkyo メッセージサーバーから過去に投稿されたコメントを遡ってダウンロードする

        Args:
            ignore_nicolive_comments (bool, default=True): ニコニコ実況に投稿され NX-Jikkyo にリアルタイムマージされたコメントを除外するかどうか

        Returns:
            list[XMLCompatibleComment]: 過去に投稿されたコメントのリスト (投稿日時昇順)

        Raises:
            curl_cffi.requests.exceptions.HTTPError: HTTP リクエストが失敗した場合
            AssertionError: 解析に失敗した場合
        """

        class CommentResponse(BaseModel):
            id: int
            thread_id: int
            no: int
            vpos: int
            date: datetime
            mail: str
            user_id: str
            premium: bool
            anonymity: bool
            content: str

        class ThreadResponse(BaseModel):
            id: int
            channel_id: str
            start_at: datetime
            end_at: datetime
            duration: int
            title: str
            description: str
            status: Literal['ACTIVE', 'UPCOMING', 'PAST']
            comments: list[CommentResponse]

        # スレッド取得 API にリクエスト
        ## 接続タイムアウトと読み取りタイムアウトを分け、経路寸断時は早期に切り上げつつ重い応答は待機する
        url = f'https://nx-jikkyo.tsukumijima.net/api/v1/threads/{self.thread_id}'
        await self.print(f'[{datetime.now().isoformat(timespec="seconds")}] GET {url} (HTTP/1.1)')
        started_at = time.monotonic()
        response = await self.http_client.get(url, timeout=self.REQUEST_TIMEOUT)
        await self.print(
            f'NX-Jikkyo response: HTTP status {response.status_code} {len(response.content or b"")} bytes, '
            f'elapsed {time.monotonic() - started_at:.2f}s'
        )
        response.raise_for_status()
        thread: ThreadResponse = TypeAdapter(ThreadResponse).validate_json(response.content or b'')
        await self.print(f'Title:  {thread.title} [{thread.status}] ({thread.id})')
        await self.print(
            f'Period: {thread.start_at.strftime("%Y-%m-%d %H:%M:%S")} ~ {thread.end_at.strftime("%Y-%m-%d %H:%M:%S")} '
            f'({thread.end_at - thread.start_at}h)'
        )
        await self.print(Rule(characters='-', style=Style(color='#E33157')), verbose_log=True)

        # 基本投稿日時昇順でソートされているはずだが、念のためここでもソートする
        ## この後の処理で date は秒単位とミリ秒単位に分割するため、ここでソートしておかないと色々面倒
        thread.comments.sort(key=lambda x: x.date)

        # NX-Jikkyo から取得したコメントデータをニコニコ XML 互換コメント形式に変換する
        xml_compatible_comments: list[XMLCompatibleComment] = []
        for comment in thread.comments:
            xml_comment = XMLCompatibleComment(
                # スレッド ID は NX-Jikkyo のスレッド ID を文字列化したものをそのまま入れる
                thread=str(comment.thread_id),
                no=comment.no,
                vpos=comment.vpos,
                date=int(comment.date.timestamp()),
                date_usec=int((comment.date.timestamp() % 1) * 1000000),
                mail=comment.mail,
                user_id=comment.user_id,
                premium=1 if comment.premium is True else None,
                anonymity=1 if comment.anonymity is True else None,
                content=comment.content,
            )
            # ニコニコ実況に投稿され NX-Jikkyo にリアルタイムマージされたコメントを除外する
            if ignore_nicolive_comments is True and comment.user_id.startswith('nicolive:') is True:
                xml_comment.user_id = xml_comment.user_id.replace('nicolive:', '')
                await self.print(str(xml_comment), verbose_log=True)
                await self.print('[yellow]Skipped a comment from nicolive.[/yellow]', verbose_log=True)
            else:
                await self.print(str(xml_comment), verbose_log=True)
                xml_compatible_comments.append(xml_comment)
            await self.print(Rule(characters='-', style=Style(color='#E33157')), verbose_log=True)

        await self.print(f'Retrieved a total of {len(xml_compatible_comments)} comments.')
        await self.print(Rule(characters='-', style=Style(color='#E33157')))
        return xml_compatible_comments

    async def print(self, *args: Any, verbose_log: bool = False, **kwargs: Any) -> None:
        """
        NXClient の動作ログをコンソールやファイルに出力する

        Args:
            verbose_log (bool, default=False): 詳細な動作ログかどうか (指定された場合、コンストラクタで verbose が指定された時のみ出力する)
        """

        # このログが詳細な動作ログで、かつ詳細な動作ログの出力が有効でない場合は何もしない
        if verbose_log is True and self.verbose is False:
            return

        # 有効ならログをコンソールに出力する
        if self.show_log is True:
            print(*args, **kwargs)

        # ログファイルのパスが指定されている場合は、ログをファイルにも出力
        # anyio.Path を使って非同期でファイルに書き込むことで、イベントループのブロックを回避する
        if self.log_path is not None:
            async with await self.log_path.open('a') as f:
                # print() の出力を文字列として構築してからファイルに書き込む
                string_buffer = io.StringIO()
                print(*args, **kwargs, file=string_buffer)
                await f.write(string_buffer.getvalue())

    async def close(self) -> None:
        """
        NXClient が保持する HTTP クライアントのリソースを解放する。
        このメソッドは冪等であり、複数回呼び出しても安全に動作する。

        NXClient の使用が完了した後は、必ずこのメソッドを呼び出してリソースを解放する必要がある。
        リソースを解放しないと、未解放の curl-cffi `AsyncSession` が蓄積し、
        メモリリークやパフォーマンス劣化の原因となる。
        """

        # 既にクローズ済みの場合は何もしない (冪等性の保証)
        if self._is_closed is True:
            return

        # curl-cffi の AsyncSession.close() を呼び出して HTTP クライアントのリソースを解放する
        await self.http_client.close()

        # curl-cffi の AsyncSession.close() と同様に、クローズ成功後にフラグを立てる
        ## close() が失敗した場合にリトライ可能にし、__del__ の ResourceWarning も抑制されないようにする
        self._is_closed = True

    def __del__(self) -> None:
        """
        close() を呼ばずに GC されたインスタンスに対して ResourceWarning を発行するセーフティネット。
        実際のリソース解放は行わない（__del__() 内で async メソッドを呼べないため）。
        """

        # __init__() がバリデーションエラー等で途中で失敗した場合、_is_closed が未設定のまま
        # __del__() が呼ばれる可能性があるため、getattr() で安全に読み取る
        ## _is_closed が存在しない場合はリソースが確保されていないため、警告は不要
        if getattr(self, '_is_closed', True) is not True:
            warnings.warn(
                f'Unclosed {self!r}. Call "await client.close()" to release resources.',
                ResourceWarning,
                source=self,
            )
