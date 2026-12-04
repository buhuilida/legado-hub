import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, expect, it, vi } from "vitest"
import { api } from "@/lib/api"
import { TxtImportCard } from "./TxtImportCard"

vi.mock("@/lib/api", () => ({ apiErrorMessage: (e: Error) => e?.message, newTxtUploadId: () => "test-upload", api: { txtImports: { eligibility: vi.fn(), job: vi.fn(), upload: vi.fn(), action: vi.fn() } } }))
function mount() { return render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><TxtImportCard bookId="book" /></QueryClientProvider>) }
beforeEach(() => { vi.resetAllMocks() })
it("开关关闭时隐藏上传入口", async () => {
  vi.mocked(api.txtImports.eligibility).mockResolvedValue({enabled:false,canUpload:false,latestJobId:"",reasonMessage:"未开启"})
  mount()
  await waitFor(() => expect(api.txtImports.eligibility).toHaveBeenCalled())
  expect(screen.queryByText("上传整本 TXT")).not.toBeInTheDocument()
})
it("官方目录未就绪时禁用上传并显示原因", async () => {
  vi.mocked(api.txtImports.eligibility).mockResolvedValue({enabled:true,canUpload:false,latestJobId:"",reasonMessage:"官方目录准备完成后可上传"})
  mount()
  expect(await screen.findByText("官方目录准备完成后可上传")).toBeInTheDocument()
  expect(screen.getByRole("button",{name:"上传整本 TXT"})).toBeDisabled()
})
it("点击上传按钮选择文件后直接开始上传", async () => {
  vi.mocked(api.txtImports.eligibility).mockResolvedValue({enabled:true,canUpload:true,latestJobId:"",reasonMessage:""})
  vi.mocked(api.txtImports.upload).mockResolvedValue({jobId:"testjob",status:"queued",error:"",encoding:"",cancelRequested:false,canCancel:true,canRollback:false,report:{}})
  vi.mocked(api.txtImports.job).mockResolvedValue({jobId:"testjob",status:"completed",error:"",encoding:"",cancelRequested:false,canCancel:false,canRollback:true,report:{appliedChapters:1}})
  const user=userEvent.setup(); mount()
  const file=new File(["第一章 归来\n整本正文"],"book.txt",{type:"text/plain"})
  await user.upload(await screen.findByLabelText("整本 TXT 文件"),file)
  await waitFor(() => expect(api.txtImports.upload).toHaveBeenCalledWith("book",file,"","test-upload",expect.any(Function)))
})
it("选择非 TXT 文件时提示且不发起上传", async () => {
  vi.mocked(api.txtImports.eligibility).mockResolvedValue({enabled:true,canUpload:true,latestJobId:"",reasonMessage:""})
  mount()
  const bad=new File(["x"],"book.pdf",{type:"application/pdf"})
  fireEvent.change(await screen.findByLabelText("整本 TXT 文件"),{target:{files:[bad]}})
  expect(await screen.findByRole("alert")).toHaveTextContent("请选择不超过 100 MiB 的非空 TXT 文件")
  expect(api.txtImports.upload).not.toHaveBeenCalled()
})

