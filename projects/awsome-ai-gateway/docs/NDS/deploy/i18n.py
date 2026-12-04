# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""deploy CLI 화면 출력 언어 선택.

기본은 한국어다. ``--en`` 또는 ``DEPLOY_LANG=en`` 이면 사용자에게 보이는
문자열만 영어로 바꾸고, 생성물·실행 명령·종료 코드는 바꾸지 않는다.
"""
from __future__ import annotations

import os
import sys

# 모듈 import 시점에도 언어를 잡는다 — argparse help 문자열처럼 main 진입 전에
# 평가되는 module-level 문자열이 있으므로, DEPLOY_LANG 과 argv 의 --en 을 여기서
# 먼저 본다. main 은 같은 규칙으로 다시 확정하고 argv 에서 --en 을 제거한다.
_LANG = "en" if (
    os.environ.get("DEPLOY_LANG", "").strip().lower() == "en"
    or "--en" in sys.argv[1:]
) else "ko"
_KO_TO_EN: dict[str, str] = {}
_EN_TO_KO: dict[str, str] = {}


def set_language(lang: str) -> None:
    global _LANG
    _LANG = "en" if lang == "en" else "ko"


def language() -> str:
    return _LANG


def tr(ko: str, en: str, *fmt_args, **fmt_kwargs) -> str:
    """현재 출력 언어의 문자열을 반환한다.

    위치 인자가 있으면 두 템플릿을 같은 값으로 포맷한다. 포맷 결과의
    한↔영 쌍을 프로세스 안에 기록해 두므로, capture notes 처럼 화면과
    생성물 양쪽에 들어가는 문자열은 생성물 쪽에서 한국어 원문으로 되돌릴
    수 있다(생성물은 언어 플래그와 무관하게 동일해야 하므로).
    """
    if fmt_args or fmt_kwargs:
        ko_text = ko.format(*fmt_args, **fmt_kwargs)
        en_text = en.format(*fmt_args, **fmt_kwargs)
        # 생성물용 한국어 원문은 인자까지 한국어여야 한다 — 영어 모드에서
        # 번역된 문자열(CaptureError 메시지, tr() 결과)이 인자로 들어오면
        # 그 인자도 한국어 원문으로 되돌려 등록한다. 반환값(화면)은 그대로.
        canon_args = tuple(_canonical_arg(a) for a in fmt_args)
        canon_kwargs = {k: _canonical_arg(v) for k, v in fmt_kwargs.items()}
        if (any(c is not a for c, a in zip(canon_args, fmt_args))
                or any(canon_kwargs[k] is not v for k, v in fmt_kwargs.items())):
            ko_canon = ko.format(*canon_args, **canon_kwargs)
        else:
            ko_canon = ko_text
    else:
        ko_text, en_text = ko, en
        ko_canon = ko_text
    if ko_text != en_text:
        _KO_TO_EN.setdefault(ko_text, en_text)
    if ko_canon != en_text:
        _KO_TO_EN.setdefault(ko_canon, en_text)
        _EN_TO_KO.setdefault(en_text, ko_canon)
    return en_text if _LANG == "en" else ko_text


def _canonical_arg(value):
    """포맷 인자 중 등록된 영어 번역문을 한국어 원문으로 바꾼다.

    예외 객체는 ``{0}`` 이 ``str(e)`` 로 포맷되므로 메시지가 등록된
    영어 문자열일 때만 한국어 문자열로 바꾼다. 그 외 값은 그대로 둔다.
    """
    if isinstance(value, str):
        return _EN_TO_KO.get(value, value)
    if isinstance(value, BaseException):
        ko = _EN_TO_KO.get(str(value))
        if ko is not None:
            return ko
    return value


def english_enabled() -> bool:
    return _LANG == "en"


def canonical_text(text: str) -> str:
    """생성물 기록용 한국어 원문 — 등록된 영어 문자열이면 한국어로 되돌린다."""
    return _EN_TO_KO.get(text, text)


def localized_text(text: str) -> str:
    """이미 포맷된 한국어 문자열의 등록된 영어 대응문을 반환한다."""
    if _LANG != "en":
        return text
    return _KO_TO_EN.get(text, text)


def configure_from_argv(argv: list[str] | tuple[str, ...] | None) -> list[str]:
    """``--en`` 을 argparse 보다 먼저 처리하고 남은 argv 를 돌려준다.

    argparse 는 root 옵션을 subcommand 뒤에 놓을 수 없으므로, 위치와 무관하게
    동작해야 하는 이 플래그만 여기서 제거한다. help 텍스트는 언어 설정 후에
    만들어져야 하므로 main 의 가장 앞에서 호출한다.
    """
    raw = list(sys.argv[1:] if argv is None else argv)
    env_en = os.environ.get("DEPLOY_LANG", "").strip().lower() == "en"
    set_language("en" if env_en or "--en" in raw else "ko")
    return [a for a in raw if a != "--en"]


def confirm(questionary, message: str, default: bool = False, **kwargs):
    """questionary.confirm 과 같은 UI에 한국어 예/아니오 키를 추가한 확인 프롬프트.

    questionary 기본 confirm 은 y/N 한 글자만 받는다. 화면 구성과 기본값은
    그대로 유지하면서 `예`/`ㅇ` 는 yes, `아니오`/`ㄴ` 는 no 로도 답할 수 있게
    한다 — 어느 출력 언어 모드에서든 두 입력 체계를 모두 받는다.
    """
    try:
        # 테스트는 questionary.confirm 을 가짜 프롬프트로 바꿔치기한다 — 그 경우
        # 실제 TUI 대신 주입된 테스트 더블을 그대로 따라야 한다.
        from questionary.prompts.confirm import confirm as stock_confirm
        if questionary.confirm is not stock_confirm:
            return questionary.confirm(message, default=default, **kwargs)
    except ImportError:
        pass
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import to_formatted_text
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.keys import Keys
        from questionary.constants import (
            DEFAULT_QUESTION_PREFIX,
            NO,
            NO_OR_YES,
            YES,
            YES_OR_NO,
        )
        from questionary.question import Question
        from questionary.styles import merge_styles_default
    except ImportError:  # pragma: no cover - questionary 내부 API 변경 방어
        return questionary.confirm(message, default=default, **kwargs)

    merged_style = merge_styles_default([kwargs.pop("style", None)])
    qmark = kwargs.pop("qmark", DEFAULT_QUESTION_PREFIX)
    auto_enter = kwargs.pop("auto_enter", True)
    instruction = kwargs.pop("instruction", None)
    status = {"answer": None, "complete": False}

    def get_prompt_tokens():
        tokens = [("class:qmark", qmark),
                  ("class:question", " {} ".format(message))]
        if instruction is not None:
            tokens.append(("class:instruction", instruction))
        elif not status["complete"]:
            tokens.append(("class:instruction", "{} ".format(YES_OR_NO if default else NO_OR_YES)))
        if status["answer"] is not None:
            tokens.append(("class:answer", YES if status["answer"] else NO))
        return to_formatted_text(tokens)

    def exit_with_result(event):
        status["complete"] = True
        event.app.exit(result=status["answer"])

    bindings = KeyBindings()

    @bindings.add(Keys.ControlQ, eager=True)
    @bindings.add(Keys.ControlC, eager=True)
    def _(event):
        event.app.exit(exception=KeyboardInterrupt, style="class:aborting")

    def key_no(event):
        status["answer"] = False
        if auto_enter:
            exit_with_result(event)

    def key_yes(event):
        status["answer"] = True
        if auto_enter:
            exit_with_result(event)

    for key in ("n", "N", "아", "ㄴ"):
        bindings.add(key)(key_no)
    for key in ("y", "Y", "예", "ㅇ"):
        bindings.add(key)(key_yes)

    @bindings.add(Keys.ControlH)
    def key_backspace(event):
        status["answer"] = None

    @bindings.add(Keys.ControlM, eager=True)
    def set_answer(event):
        if status["answer"] is None:
            status["answer"] = default
        exit_with_result(event)

    @bindings.add(Keys.Any)
    def other(event):
        """다른 입력은 무시한다 (questionary.confirm 과 동일)."""

    return Question(PromptSession(
        get_prompt_tokens, key_bindings=bindings, style=merged_style, **kwargs).app)
