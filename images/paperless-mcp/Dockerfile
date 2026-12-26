ARG OWNER=barryw
ARG REPO=PaperlessMCP

# Upstream ships no release binaries and only a linux/amd64 image, so the
# tagged source is fetched and built here instead of pulling a binary.
FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS fetch

ARG OWNER
ARG REPO
ARG VERSION

RUN apk add --no-cache curl patch tar && \
  mkdir -p /src && \
  curl -sSL "https://github.com/${OWNER}/${REPO}/archive/refs/tags/v${VERSION}.tar.gz" \
    | tar xzf - --strip-components=1 -C /src && \
  printf '%s' "${VERSION}" > /src/.version

# Adds paperless_documents_view_page. Drop the patch once upstream has it.
COPY patches /patches
RUN patch -d /src -p1 < /patches/view-page.patch

FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:20ea3ff66cb468380b277c332b64cf816a385e44179a11f43fbd9385de4b0f60 AS build

# renovate: datasource=nuget depName=PDFtoImage
ARG PDFTOIMAGE_VERSION=6.1.0

WORKDIR /src
COPY --from=fetch /src .

# The patch pins a version Renovate cannot see, so the tracked one replaces it.
RUN dotnet add PaperlessMCP package PDFtoImage --version "${PDFTOIMAGE_VERSION}"

# An upstream release can change what the patch relies on without conflicting.
RUN dotnet test PaperlessMCP.Tests --filter FullyQualifiedName~DocumentPageTools

# Directory.Build.props reads the version from /p:Version and otherwise stamps
# the assembly 0.0.0-local. PDF rendering brings native libraries, so publish only
# those for the platform being built.
RUN dotnet publish PaperlessMCP/PaperlessMCP.csproj \
  -c Release --use-current-runtime --self-contained false -o /app/publish "/p:Version=$(cat .version)"

# Microsoft's chiseled base is the distroless equivalent for .NET: no shell, no
# package manager, non-root by default. distroless/static cannot be used because
# a framework-dependent build needs the runtime present.
FROM mcr.microsoft.com/dotnet/aspnet:10.0-noble-chiseled@sha256:b0d2fb5222beaf8dd6501192a8cafbef42a04fcfcc72602ecd4c4e756aacc2fb

WORKDIR /app
COPY --from=build /app/publish .

ENV ASPNETCORE_URLS=http://+:5000
ENV MCP_PORT=5000

# Page rendering in a 512 MB container. By default glibc holds on to freed page
# bitmaps, and .NET lets its heap grow to 75% of the limit, leaving too little for them.
ENV MALLOC_MMAP_THRESHOLD_=131072
ENV DOTNET_GCHeapHardLimit=0xC000000

EXPOSE 5000
ENTRYPOINT ["dotnet", "PaperlessMCP.dll"]
