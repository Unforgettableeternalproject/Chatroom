#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>
#include <windows.h>

#include "flutter_window.h"
#include "utils.h"

namespace {

// 單一實例：debug 與 release 用不同名稱，開發時不會被已安裝的版本擋掉。
#ifdef NDEBUG
constexpr const wchar_t kSingleInstanceMutex[] =
    L"Local\\ChatroomApp.SingleInstance";
#else
constexpr const wchar_t kSingleInstanceMutex[] =
    L"Local\\ChatroomApp.SingleInstance.Debug";
#endif

// 與 win32_window.cpp 的視窗類別、main 建立視窗時的標題一致。
constexpr const wchar_t kRunnerWindowClass[] = L"FLUTTER_RUNNER_WIN32_WINDOW";
constexpr const wchar_t kRunnerWindowTitle[] = L"Chatroom";

// 把既有實例的視窗叫回前景，含縮到系統匣（window_manager hide）的狀態。
// 匣模式的「隱藏」就是原生 ShowWindow(SW_HIDE)，Dart 端沒有另外記
// 「是否隱藏」的旗標，所以這裡直接顯示即可，兩邊不會不一致。
void ActivateExistingWindow() {
  HWND hwnd = ::FindWindowW(kRunnerWindowClass, kRunnerWindowTitle);
  if (hwnd == nullptr) return;
  if (::IsIconic(hwnd)) {
    ::ShowWindow(hwnd, SW_RESTORE);
  } else if (!::IsWindowVisible(hwnd)) {
    ::ShowWindow(hwnd, SW_SHOW);
  }
  // 這個進程是使用者剛啟動的，持有前景權限；舊實例本身沒有。
  ::SetForegroundWindow(hwnd);
}

}  // namespace

int APIENTRY wWinMain(_In_ HINSTANCE instance, _In_opt_ HINSTANCE prev,
                      _In_ wchar_t *command_line, _In_ int show_command) {
  // 單一實例：已有同名 Mutex 就喚起既有視窗後結束。
  HANDLE single_instance = ::CreateMutexW(nullptr, TRUE, kSingleInstanceMutex);
  if (single_instance != nullptr && ::GetLastError() == ERROR_ALREADY_EXISTS) {
    ActivateExistingWindow();
    ::CloseHandle(single_instance);
    return EXIT_SUCCESS;
  }

  // Attach to console when present (e.g., 'flutter run') or create a
  // new console when running with a debugger.
  if (!::AttachConsole(ATTACH_PARENT_PROCESS) && ::IsDebuggerPresent()) {
    CreateAndAttachConsole();
  }

  // Initialize COM, so that it is available for use in the library and/or
  // plugins.
  ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

  flutter::DartProject project(L"data");

  std::vector<std::string> command_line_arguments =
      GetCommandLineArguments();

  project.set_dart_entrypoint_arguments(std::move(command_line_arguments));

  FlutterWindow window(project);
  Win32Window::Point origin(10, 10);
  Win32Window::Size size(1280, 720);
  if (!window.Create(L"Chatroom", origin, size)) {
    return EXIT_FAILURE;
  }
  window.SetQuitOnClose(true);

  ::MSG msg;
  while (::GetMessage(&msg, nullptr, 0, 0)) {
    ::TranslateMessage(&msg);
    ::DispatchMessage(&msg);
  }

  ::CoUninitialize();
  if (single_instance != nullptr) ::CloseHandle(single_instance);
  return EXIT_SUCCESS;
}
