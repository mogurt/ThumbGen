#include <thumbgen/core.h>
#include "selection.h"
#include "exr_profile.h"
#include "color_input.h"
#include "cms_input.h"
#include "colour_plan.h"
#include "png_scanline.h"
#include "c2_resize.h"
#include "c2_png_rows.h"
#include "jpeg_rows.h"
#include "exr_rows.h"
#include "png_rows.h"
#include "tiff_rows.h"
#include "other_rows.h"
#include "psd_rows.h"
#ifdef THUMBGEN_C2_PNG_STREAM
#include "c2_memory.h"
#include "c2_png_metadata.h"
#endif
#include "cmyk_jpeg.h"
#include "build_info.h"
#include "files.h"
#include "quantize.h"
#include "resize_srgb.h"
#include "output_fault.h"
#include <exception>
#include "data_image.h"
#include "selected_input.h"
#include "cryptomatte.h"
#include "sampled_id.h"
#include "deep_selection.h"
#include "deep_flatten.h"
#include <OpenColorIO/OpenColorIO.h>
#include <OpenImageIO/color.h>
#include <OpenImageIO/imagebuf.h>
#include <OpenImageIO/imagebufalgo.h>
#include <OpenImageIO/imageio.h>
#include <OpenImageIO/filesystem.h>
#include <OpenImageIO/parallel.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cctype>
#include <cmath>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <limits>
#include <map>
#include <stdexcept>
#ifdef _WIN32
#define NOMINMAX
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace thumbgen {
namespace fs = std::filesystem;
namespace iba = OIIO::ImageBufAlgo;
using Clock = std::chrono::steady_clock;
using Failure=detail::FileFailure;
template<class Sample>
static void gray_rows_to_rgb(const void* source,float* out,std::size_t count,int components) {
    const auto* bytes=static_cast<const unsigned char*>(source);
    const auto read=[&](std::size_t index) {
        Sample value;
        std::memcpy(&value,bytes+index*sizeof(Sample),sizeof(Sample));
        return float(value)*(1.0f/std::numeric_limits<Sample>::max());
    };
    // Native blocks carry one luminance sample and, optionally, one alpha.
    // Expand only into the float block used for colour processing and resize.
    const bool alpha=components==4;
    for(std::size_t i=0;i<count;++i) {
        const auto native=i*(alpha?2:1);
        auto* pixel=out+i*components;
        std::fill_n(pixel,3,read(native));
        if(alpha)pixel[3]=read(native+1);
    }
}
// OIIO's IOFile does not propagate fflush/fclose errors. Keep ownership of
// the stream, and latch short writes even when a codec ignores their result.
static void write_preview(const OIIO::ImageBuf& source,const fs::path& path,int threads,bool canonical_rgba TG_EXR_PROFILE_PARAM) {
    const auto& original=source.spec();
    if(original.format!=OIIO::TypeDesc::FLOAT || original.depth!=1 || original.deep ||
       (original.nchannels!=3 && original.nchannels!=4) || !source.localpixels() || !source.contiguous())
        throw Failure("encode_failed","expected a contiguous FLOAT RGB/RGBA preview");
    TG_EXR_TICK(quantize_tick);
    auto spec=original;spec.set_format(OIIO::TypeDesc::UINT8);
    spec.attribute("oiio:BitsPerSample",8);
    OIIO::ImageBuf image(spec);
    if(!image.localpixels() || !image.contiguous())throw Failure("encode_failed","cannot allocate UINT8 preview");
    const auto* input=static_cast<const float*>(source.localpixels());
    auto* output=static_cast<std::uint8_t*>(image.localpixels());
    const auto stride=canonical_rgba?4:1;
    const auto count=original.image_bytes()/sizeof(float)/stride;
    OIIO::parallel_for_chunked(0,static_cast<int64_t>(count),0,[&](int64_t begin,int64_t end) {
        if(canonical_rgba)
            detail::quantize_rgba8(input+begin*4,output+begin*4,static_cast<size_t>(end-begin));
        else detail::quantize_u8(input+begin,output+begin,static_cast<size_t>(end-begin));
    },OIIO::paropt(threads,OIIO::paropt::SplitDir::Y,65536));
    TG_EXR_TOCK(quantize_tick,"exr_quantize_allocate_ms");
    TG_EXR_TICK(png_tick);
    struct CheckedFile final : OIIO::Filesystem::IOFile {
        int failure=0;
        explicit CheckedFile(FILE* file):IOFile(file,Write) {}
        // JPEG's IOFile fast path bypasses IOProxy and uses libjpeg's default
        // fatal stdio error handler (exit on ENOSPC). A distinct proxy type
        // selects OIIO's supported memory destination, followed by our checked
        // write. PNG/WebP continue to write through the proxy directly.
        const char* proxytype() const override {return "thumbgen_checked";}
        void failed() { if(!failure)failure=errno?errno:EIO; }
        size_t write(const void* data,size_t size) override {
            auto n=IOFile::write(data,size);if(n!=size)failed();return n;
        }
        size_t pwrite(const void* data,size_t size,int64_t offset) override {
            auto n=IOFile::pwrite(data,size,offset);if(n!=size)failed();return n;
        }
        bool seek(int64_t offset) override {
            auto ok=IOFile::seek(offset);if(!ok)failed();return ok;
        }
    };
    std::unique_ptr<FILE,decltype(&std::fclose)> stream(
        OIIO::Filesystem::fopen(path.u8string(),"w+b"),&std::fclose);
    if(!stream)throw Failure("encode_failed",detail::error_message({errno,std::generic_category()}));
    CheckedFile proxy(stream.get());
    image.set_write_ioproxy(&proxy);
    bool written;
    try { written=image.write(path.u8string(),OIIO::TypeDesc::UINT8); }
    catch(...) {image.set_write_ioproxy(nullptr);throw;}
    image.set_write_ioproxy(nullptr);
    TG_EXR_TOCK(png_tick,"exr_png_write_ms");
    TG_EXR_TICK(flush_tick);
    if(std::fflush(stream.get())!=0 || std::ferror(stream.get()))proxy.failed();
    if(std::fclose(stream.release())!=0)proxy.failed();
    TG_EXR_TOCK(flush_tick,"exr_output_close_ms");
    if(proxy.failure)throw Failure("encode_failed",detail::error_message({proxy.failure,std::generic_category()}));
    if(!written)throw Failure("encode_failed",image.geterror());
}
static void check(bool ok, const OIIO::ImageBuf& image, const char* code) {
    if (!ok) throw Failure(code,image.geterror());
}
static double ms(Clock::time_point start) {
    return std::chrono::duration<double,std::milli>(Clock::now()-start).count();
}
static Json spec_json(const OIIO::ImageSpec& s, int part) {
    return {{"part",part},{"name",s.get_string_attribute("oiio:subimagename")},
        {"width",s.width},{"height",s.height},{"channels",s.channelnames},
        {"sample_type",s.format.c_str()},{"deep",s.deep},
        {"compression",s.get_string_attribute("compression")},
        {"data_window",{s.x,s.y,s.width,s.height}},
        {"display_window",{s.full_x,s.full_y,s.full_width,s.full_height}},
        {"colour_space",s.get_string_attribute("oiio:ColorSpace")}};
}
static void copy_preview_resolution(const OIIO::ImageSpec& source,OIIO::ImageSpec& preview) {
    // Bounded Cryptomatte previews carry only resolution metadata from the
    // source spec, which can also contain manifests and unrelated attributes.
    for(const char* name:{"PixelAspectRatio","XResolution","YResolution"})
        if(source.find_attribute(name))preview.attribute(name,source.get_float_attribute(name));
    const auto unit=source.get_string_attribute("ResolutionUnit");
    for(const char* name:{"none","in","inch","cm","m","meter"})
        if(OIIO::Strutil::iequals(unit,name)) {
            preview.attribute("ResolutionUnit",name);
            break;
        }
}
static const char* psd_compression_name(unsigned compression) {
    static constexpr const char* names[]={"raw","rle","zip","zip_prediction"};
    return names[compression];
}
static Json candidates_json(const OIIO::ImageSpec& spec,int part) {
    Json result=Json::array();
    for(const auto& candidate:detail::classify(spec))result.push_back(detail::candidate_json(spec,candidate,part));
    return result;
}

static std::string resolve_icc_bridge(const OIIO::ColorConfig& config,const std::string& config_name) {
    constexpr const char* standard="srgb_rec709_scene";
    const std::string name(config.resolve(standard));
    bool declared=config_name=="ocio://default";
    if(!declared) {
        // OIIO may infer an interop ID from aliases. Inspect the actual OCIO
        // declaration for noncanonical names and retain the legacy canonical name.
        namespace OCIO=OCIO_NAMESPACE;
        try {
            const auto ocio=OCIO::Config::CreateFromFile(config_name.c_str());
            const auto space=ocio->getColorSpace(standard);
            declared=space && name==space->getName() && !space->isData() &&
                space->getReferenceSpaceType()==OCIO::REFERENCE_SPACE_SCENE &&
                (name==standard || std::string_view(space->getInteropID())==standard);
        } catch(const OCIO::Exception& error) {
            throw Failure("colour_config_failed",error.what());
        }
    }
    if(!declared || name.empty() || config.get_color_interop_id(name)!=standard || config.isColorSpaceLinear(name))
        throw Failure("colour_input_unsupported","ICC requires a declared standard srgb_rec709_scene OCIO bridge");
    return name;
}

struct Engine::Impl {
    Engine::Observer observer;
    Engine::Control control;
    bool converting=false;
    struct Pin {Json key,request;bool named;};
    std::map<std::string,Pin> sequences;
    struct Config {
        OIIO::ColorConfig colour;
        std::string icc_bridge;
        explicit Config(const std::string& name):colour(name) {}
    };
    std::map<std::string,std::unique_ptr<Config>> configs;
    Config& config(const std::string& name) {
        auto found=configs.find(name);
        if(found!=configs.end())return *found->second;
        auto value=std::make_unique<Config>(name);
        // Do not cache failed configs: geterror() clears the error, and a later
        // job must not accidentally reuse OIIO's fallback as a valid config.
        if(value->colour.has_error())throw Failure("colour_config_failed",value->colour.geterror());
        auto* result=value.get();configs.emplace(name,std::move(value));return *result;
    }
};
Engine::Engine(Observer observer) : impl_(std::make_unique<Impl>()) {impl_->observer=std::move(observer);}
Engine::~Engine() = default;
void Engine::set_control(Control control) {
    if(impl_->converting)throw std::logic_error("cannot change control hooks during conversion");
    if(bool(control.reserve)!=bool(control.commit))throw std::invalid_argument("reserve and commit hooks must be paired");
    impl_->control=std::move(control);
}
Json Engine::sequence_lock(const std::string& id) const {
    auto pin=impl_->sequences.find(id);if(pin==impl_->sequences.end())return nullptr;
    return {{"key",pin->second.key},{"request",pin->second.request},{"named",pin->second.named}};
}
void Engine::forget_sequence_lock(const std::string& id) {
    if(impl_->converting)throw std::logic_error("cannot forget a sequence lock during conversion");
    impl_->sequences.erase(id);
}
void Engine::restore_sequence_lock(const std::string& id,const Json& lock) {
    if(impl_->converting)throw std::logic_error("cannot restore a sequence lock during conversion");
    auto valid=[](bool ok){if(!ok)throw std::invalid_argument("invalid internal sequence lock");};
    valid(!id.empty() && lock.is_object() && lock.size()==3 && lock.contains("key") && lock.contains("request") && lock.contains("named"));
    valid(lock["named"].is_boolean());const bool named=lock["named"].get<bool>();
    const auto& key=lock["key"];const auto& request=lock["request"];
    const bool deep=key.is_object() && key.contains("deep");
    valid(key.is_object() && key.size()==(named?4u:5u)+(deep?1u:0u));
    for(const char* field:{"part_name","group","kind"})valid(key.contains(field) && key[field].is_string());
    const bool auto_request=request.is_object() && request.contains("auto_preview");
    const bool explicit_data=request.is_object() && request.contains("data");
    const bool data=explicit_data || (auto_request && key["kind"]=="data");
    const bool opacity=key["kind"]=="deep";
    valid(!key["group"].get<std::string>().empty() && (data?key["kind"]=="data":(key["kind"]=="colour" || key["kind"]=="grey" || (opacity && deep))));
    valid(named?!key["part_name"].get<std::string>().empty():key["part_name"]=="");
    if(named)valid(!key.contains("part"));else valid(key.contains("part") && key["part"].is_number_integer() && key["part"]==0);
    valid(key.contains("channels") && key["channels"].is_array());
    const auto count=key["channels"].size();
    valid(data?count>=1:opacity?(count==2 || count==3):(count==3 || count==4));
    for(const auto& channel:key["channels"])valid(channel.is_string() && !channel.get<std::string>().empty());
    const bool deep_request=request.is_object() && request.contains("deep_mode");
    valid(request.is_object() && request.size()==4u+(explicit_data?1u:0u)+(auto_request?1u:0u)+(deep_request?1u:0u));
    if(auto_request) {
        const auto& invalid=request["auto_preview"];
        valid(!explicit_data && (invalid=="black" || invalid=="magenta" || invalid=="error"));
        if(data)valid(key["channels"].size()>=2 && key["channels"].size()%2==0);
    }
    if(deep_request)valid(!data && request["deep_mode"]=="flatten");
    if(opacity) {
        const auto& mapping=key["deep"];
        valid(auto_request && !deep_request && key["group"]=="A" && mapping.is_object() && mapping.size()==4 &&
            mapping.contains("policy") && mapping["policy"]=="deep-opacity-mapping-v1" &&
            mapping.contains("alpha") && mapping["alpha"]==key["channels"][0] &&
            mapping.contains("z") && mapping["z"]==key["channels"][1] &&
            mapping.contains("zback") && mapping["zback"]==(count==3?key["channels"][2]:Json("")));
        const std::array<const char*,3> components{"a","z","zback"};
        for(size_t i=0;i<count;++i) {
            auto name=key["channels"][i].get<std::string>();
            std::transform(name.begin(),name.end(),name.begin(),[](unsigned char c){return char(std::tolower(c));});
            valid(name==components[i]);
        }
    } else if(deep) {
        valid(deep_request && !data && key["channels"].size()==3);
        const auto& mapping=key["deep"];
        valid(mapping.is_object() && mapping.size()==6 && mapping.contains("policy") && mapping["policy"]=="deep-mapping-v2");
        valid(mapping.contains("colour") && mapping["colour"]==key["channels"] && mapping.contains("alpha") && mapping["alpha"].is_array() && mapping["alpha"].size()==3);
        for(const auto& name:mapping["alpha"])valid(name.is_string() && !name.get<std::string>().empty());
        valid(mapping.contains("z") && mapping["z"].is_string() && !mapping["z"].get<std::string>().empty() && mapping.contains("zback") && mapping["zback"].is_string());
        auto component=[](std::string name) {
            auto dot=name.rfind('.');if(dot!=std::string::npos)name=name.substr(dot+1);
            std::transform(name.begin(),name.end(),name.begin(),[](unsigned char c){return char(std::tolower(c));});return name;
        };
        auto layer=[](const std::string& name){auto dot=name.rfind('.');return dot==std::string::npos?std::string{}:name.substr(0,dot);};
        const auto z=mapping["z"].get<std::string>(),back=mapping["zback"].get<std::string>();
        valid(layer(z).empty() && component(z)=="z" && (back.empty() || (layer(back).empty() && component(back)=="zback")));
        for(int c=0;c<3;++c) {
            const auto colour_name=key["channels"][c].get<std::string>(),alpha_name=mapping["alpha"][c].get<std::string>();
            const auto colour_layer=layer(colour_name),alpha_layer=layer(alpha_name);
            const auto base=component(colour_name),alpha=component(alpha_name);
            valid(alpha_layer.empty() || alpha_layer==colour_layer || colour_layer.rfind(alpha_layer+".",0)==0);
            valid(alpha=="a" || (base=="r" && alpha=="ar") || (base=="g" && alpha=="ag") || (base=="b" && alpha=="ab"));
        }
        valid(mapping.contains("shared_alpha") && mapping["shared_alpha"].is_boolean() &&
            mapping["shared_alpha"]==(mapping["alpha"][0]==mapping["alpha"][1] && mapping["alpha"][0]==mapping["alpha"][2]));
    }
    if(explicit_data) {
        const auto& options=request["data"];
        valid(options.is_object() && options.size()==4 && options.contains("mode") && options["mode"].is_string() && options.contains("range") && options["range"].is_array() &&
            options.contains("invalid_values") && options["invalid_values"].is_string() && options.contains("policy") && options["policy"]=="v1");
        for(const auto& number:options["range"])valid(number.is_number());
        auto mapping=detail::data_mapping(options["mode"].get<std::string>(),options["range"].get<std::vector<double>>(),options["invalid_values"].get<std::string>());
        valid(mapping.mode!=detail::DataMode::colour && mapping.mode!=detail::DataMode::automatic);
        valid(mapping.mode==detail::DataMode::cryptomatte?(count>=2 && count%2==0):mapping.mode==detail::DataMode::normal || mapping.mode==detail::DataMode::id_rgb?count==3:mapping.mode==detail::DataMode::vector?(count==2 || count==3):count==1);
    }
    for(const char* field:{"part_name","channels","strategy"})valid(request.contains(field) && request[field].is_string());
    valid(request["strategy"]=="primary" || request["strategy"]=="root_rgb");
    valid(request.contains("part") && request["part"].is_number_integer());
    auto part=request["part"].get<long double>();valid(part>=-1 && part<=std::numeric_limits<int>::max());
    valid(part<0 || request["part_name"]=="");
    valid(request["part_name"]=="" || request["part_name"]==key["part_name"]);
    valid(request["channels"]=="" || request["channels"]==key["group"]);
    if(explicit_data)valid(request["channels"]!="");
    if(auto_request && (data || opacity))valid(part==-1 && request["part_name"]=="" && request["channels"]=="");
    valid(named || part<=0);
    auto previous=sequence_lock(id);
    if(!previous.is_null()) {valid(previous==lock);return;}
    impl_->sequences.emplace(id,Impl::Pin{key,request,named});
}

Json Engine::capabilities() {
    Json output_formats=Json::array();
    for(const char* format:{"jpeg","png","webp"})
        if(OIIO::ImageOutput::create(std::string("capability.")+format))output_formats.push_back(format);
    return {{"schema_version",1},{"type","capabilities"},{"version",THUMBGEN_BUILD_VERSION},
        {"oiio_version",OIIO_VERSION_STRING},{"input_plugins",OIIO::get_string_attribute("input_format_list")},
        {"output_plugins",OIIO::get_string_attribute("output_format_list")},
        {"build",{{"revision",THUMBGEN_SOURCE_REVISION},{"dirty",THUMBGEN_SOURCE_DIRTY},
            {"compiler",THUMBGEN_COMPILER},{"platform",THUMBGEN_PLATFORM},{"architecture",THUMBGEN_ARCH}}},
        {"cpu",{{"runtime_simd",OIIO::get_string_attribute("hw:simd")},{"oiio_simd",OIIO::get_string_attribute("build:simd")}}},
        {"selection_policy","v2"},
        {"quantization","unorm8-half-up-v1"},
        {"png_encoding",{{"compression_levels",{{"fast",1},{"balanced",3},{"quality",6}}},{"filter","adaptive"}}},
#ifdef THUMBGEN_C2_PNG_STREAM
        {"colour_processing",{"reference","srgb8-linear-v1","integer-linear-v1","integer-linear-stream-v1"}},
#else
        {"colour_processing",{"reference","srgb8-linear-v1","integer-linear-v1"}},
#endif
        {"icc_engines",{"LittleCMS2 2.20","skcms"}},
        {"visualization_modes",{"auto","colour","depth","normal","vector","id","id_rgb","cryptomatte"}},
        {"deep_modes",{"reject","flatten"}},
        {"deep_compressions",detail::bounded_deep_zstd_available()?Json::array({"none","rle","zips","zstd"}):Json::array({"none","rle","zips"})},
        {"libraries",OIIO::get_string_attribute("library_list")},
        {"output_formats",output_formats},{"presets",{"fast","balanced","quality"}},
        {"defaults",{{"format","jpeg"},{"quality",90},{"size",{1024,1024}},
                     {"background","black"},{"preset","balanced"}}},
        {"limitations",{"Deep flattening is opt-in for associated linear HALF/FLOAT colour with matching alpha and base-layer Z; compression support depends on the runtime Core capability",
            "Deep positive-infinity points are supported; finite-front infinite-back volumes are refused",
            "batch defaults to one worker; explicit execution budgets enable a bounded process pool",
            "max_decode_mib limits decoded source buffer, not process RSS"}}};
}

Json Engine::inspect(const std::string& input) {
    Json result{{"schema_version",1},{"type","inspection"},{"input",input},{"ok",false}};
    std::optional<detail::OtherRowsProbe> other;
    try {
        constexpr auto unlimited=std::numeric_limits<std::uint64_t>::max();
        const auto jpeg=detail::probe_jpeg(input,unlimited);
        std::error_code ec;
        const auto bytes=jpeg?0:fs::file_size(fs::u8path(input),ec);
        std::optional<detail::PsdProbe> psd;
        if(!jpeg && !ec) {
            psd=detail::probe_psd_rows(input,bytes,unlimited,std::numeric_limits<std::size_t>::max(),false);
            if(!psd)
                other=detail::probe_other_rows(input,bytes,unlimited,OIIO::ImageSpec{},std::numeric_limits<std::size_t>::max());
        }
        // Raw and RLE still expose their layers through the plugin. ZIP
        // composite metadata is available without opening an OIIO decoder.
        const auto* spec=jpeg?&jpeg->spec:psd && psd->compression>=2?&psd->spec:
            other && other->spec?&*other->spec:nullptr;
        if(spec) {
            auto part=spec_json(*spec,0);
            if(psd)part["compression"]=psd_compression_name(psd->compression);
            part["candidates"]=candidates_json(*spec,0);
            result["parts"]=Json::array({std::move(part)});result["ok"]=true;
            return result;
        }
    } catch(const Failure& error) {
        result["error"]={{"code","open_failed"},{"message",error.what()}};
        return result;
    }
    auto in=other?OIIO::ImageInput::create(other->format):OIIO::ImageInput::open(input);
    if(other && in) {
        OIIO::ImageSpec ignored;
        if(!in->open(input,ignored)) {
            result["error"]={{"code","open_failed"},{"message",in->geterror()}};
            return result;
        }
    }
    if(!in){result["error"]={{"code","open_failed"},{"message",OIIO::geterror()}};return result;}
    result["parts"]=Json::array();
    OIIO::ImageSpec spec;
    for(int part=0;in->seek_subimage(part,0,spec);++part) {
        auto value=spec_json(spec,part);value["candidates"]=candidates_json(spec,part);
        const auto crypto=detail::crypto_names(spec);if(!crypto.empty())value["cryptomatte_families"]=crypto;
        result["parts"].push_back(value);
    }
    if(result["parts"].empty()) {
        result["error"]={{"code","metadata_failed"},{"message",in->geterror()}};
        return result;
    }
    result["ok"]=true;
    return result;
}

Json Engine::convert(const Job& job) {
    if(impl_->converting)throw std::logic_error("Engine conversion is not reentrant");
    struct Active {bool& value;explicit Active(bool& v):value(v){value=true;}~Active(){value=false;}} active{impl_->converting};
    auto started=Clock::now();
    Json r{{"schema_version",1},{"type","result"},{"id",job.id},{"input",job.input},
           {"ok",false},{"status","failed"},{"outputs",Json::array()},{"warnings",Json::array()}};
    if(!job.sequence_id.empty())r["sequence_id"]=job.sequence_id;
#if defined(THUMBGEN_EXR_PROFILE) && THUMBGEN_EXR_PROFILE
    detail::ExrProfile profile(r);
#endif
    std::string stage="open";
    bool automatic_exr_selection=false;
    auto warn_unresolved=[&](const std::string& code) {
        if(automatic_exr_selection)r["warnings"].push_back(std::string(detail::exr_auto_unresolved)+"error_code="+code);
    };
    auto selection_failure=[&](const char* code,const char* message) {
        warn_unresolved(code);
        return Failure(code,message);
    };
    try {
        detail::DataMapping mapping;
        try {mapping=detail::data_mapping(job.options.visualization,job.options.data_range,job.options.invalid_values);}
        catch(const std::invalid_argument& error){throw Failure("visualization_options_invalid",error.what());}
        const bool automatic=mapping.mode==detail::DataMode::automatic;
        bool data=mapping.mode!=detail::DataMode::colour && !automatic;
        const bool categorical=mapping.mode==detail::DataMode::id || mapping.mode==detail::DataMode::id_rgb;
        bool crypto=mapping.mode==detail::DataMode::cryptomatte;
        std::string crypto_family=job.options.channels;
        if((!job.options.deep_mode.empty() && job.options.deep_mode!="reject" && job.options.deep_mode!="flatten") ||
            job.options.deep_samples_per_pixel<1 || job.options.deep_samples_per_pixel>1048576 || (data && job.options.deep_mode=="flatten"))
            throw Failure("deep_options_invalid","invalid Deep options or non-colour visualization");
        if(data && (job.options.channels.empty() || job.options.input_space!="auto" || !job.options.ocio_config.empty() || !job.options.display.empty() || !job.options.view.empty()))
            throw Failure("visualization_options_invalid","data visualization needs explicit channels and does not accept colour transform options");
        OIIO::attribute("threads",job.options.threads);
        OIIO::attribute("exr_threads",job.options.threads);
        auto tick=Clock::now();
        const auto source_path=fs::u8path(job.input);
        detail::SourceStamp stamp;
        try {stamp=detail::source_stamp(source_path);}
        catch(const Failure& e) {
            std::error_code ec;
            if(!fs::exists(source_path,ec) && !ec)throw Failure("open_failed",e.what());
            throw;
        }
        r["source_check"]={{"method","identity_size_mtime"},{"checks",0},{"stable",true}};
        auto verify_source=[&]() {
            TG_EXR_TICK(source_check_tick);
            r["source_check"]["checks"]=r["source_check"]["checks"].get<int>()+1;
            if(!detail::source_matches(source_path,stamp)) {
                r["source_check"]["stable"]=false;
                throw Failure("source_changed","source identity, size or mtime changed during processing",true);
            }
            TG_EXR_TOCK(source_check_tick,"exr_source_verify_ms");
        };
        OIIO::ImageSpec read_config;
        // Ask unassociated formats to return straight RGB. In particular WebP
        // and PNG otherwise associate their nonlinear RGB in different spaces.
        read_config.attribute("oiio:UnassociatedAlpha",1);
        const auto decode_budget=detail::checked_bytes_mul(job.options.max_decode_mib,detail::bounded_mib);
        bool container_icc=false;
        std::optional<detail::JpegProbe> jpeg;
        std::optional<detail::OtherRowsProbe> other;
        std::optional<detail::PsdProbe> psd;
        std::string probed_format;
        try {
            const bool auto_input=!data && job.options.input_space=="auto";
            const auto limit=auto_input?detail::icc_profile_limit:std::numeric_limits<std::size_t>::max();
            const bool psd_composite=!data && job.options.part_name.empty() &&
                (job.options.part==0 || (job.options.part<0 && job.options.channels.empty()));
            // OIIO opens progressive JPEGs by starting the decompressor.
            // Keep that allocation out of metadata preparation.
            jpeg=detail::probe_jpeg(job.input,decode_budget,limit);
            if(jpeg)probed_format="jpeg";
            else if(detail::preflight_png_header(source_path,decode_budget))probed_format="png";
            else if(detail::preflight_tiff_header(source_path,decode_budget))probed_format="tiff";
            else if(detail::preflight_exr_header(job.input))probed_format="openexr";
            else if(psd_composite &&
                    (psd=detail::probe_psd_rows(job.input,stamp.size,decode_budget,limit,auto_input)))
                probed_format="psd";
            else if((other=detail::probe_other_rows(job.input,stamp.size,decode_budget,read_config,limit)))
                probed_format=other->format;
            container_icc=!data && (psd?psd->has_icc:jpeg?jpeg->has_icc:detail::container_has_icc(job.input,limit));
        }
        catch(const detail::CmsFailure& error){throw Failure("colour_input_unsupported",error.what());}
        OIIO::ImageInput::unique_ptr in;
        auto open_input=[&] {
            if(probed_format.empty())in=OIIO::ImageInput::open(job.input,&read_config);
            else {
                in=OIIO::ImageInput::create(probed_format);
                if(in) {
                    OIIO::ImageSpec ignored;
                    if(in->open(job.input,ignored,read_config))return;
                    auto error=in->geterror();verify_source();throw Failure("open_failed",error);
                }
            }
            if(!in){auto error=OIIO::geterror();verify_source();throw Failure("open_failed",error);}
        };
        const bool deferred_other=other && other->spec.has_value();
        std::optional<OIIO::ParamValue> psd_profile;
        if(psd) {
            // Selection snapshots copy their ImageSpecs. Keep the PSD
            // profile out of those snapshots and transfer it after selection.
            auto& attributes=psd->spec.extra_attribs;
            auto profile=attributes.find(OIIO::string_view("ICCProfile"));
            if(profile!=attributes.end()) {
                psd_profile.emplace(std::move(*profile));
                attributes.erase(profile);
            }
        }
        const auto* deferred_spec=psd?&psd->spec:jpeg?&jpeg->spec:deferred_other?&*other->spec:nullptr;
        if(!deferred_spec)open_input();
        const std::string input_format=deferred_spec?probed_format:in->format_name();
        const bool can_auto_crypto=detail::auto_cryptomatte_allowed(job.options) && input_format=="openexr";
        const bool use_auto_exr_preferences=can_auto_crypto && job.options.selection_policy=="primary";
        automatic_exr_selection=automatic && input_format=="openexr" && job.options.part<0 &&
            job.options.part_name.empty() && job.options.channels.empty();
#if defined(THUMBGEN_EXR_PROFILE) && THUMBGEN_EXR_PROFILE
        profile.enable(input_format=="openexr");
#endif
        if(!data && !psd && detail::container_separated_colour(job.input))
            throw Failure("colour_input_unsupported","CMYK/separated input requires an external profile-aware conversion to RGB");
        stage="selection";
        OIIO::ImageSpec spec;
        std::vector<int> channels;
        int part=-1;
        const std::string selection_basis=job.options.part>=0 || !job.options.part_name.empty()?
            (job.options.channels.empty()?"explicit_part":"explicit_part_channels"):
            (job.options.channels.empty()?"automatic":"explicit_channels");
        r["selection"]={{"policy","v2"},{"strategy",job.options.selection_policy},{"basis",selection_basis},{"lock_status","none"},
            {"candidates",Json::array()}};
        struct Choice {int part;OIIO::ImageSpec spec;detail::Candidate candidate;};
        std::vector<Choice> choices,all_choices,opacity_choices;
        int part_count=0,crypto_part=-1;
        const bool explicit_part=job.options.part>=0 || !job.options.part_name.empty();
        bool part_exists=false,has_deep=false,has_data=false,matched_group=false;
        std::vector<OIIO::ImageSpec> crypto_parts;
        std::vector<std::string> crypto_families;
        std::optional<detail::CryptoLayout> crypto_layout;
        if(can_auto_crypto) {
            // Family metadata can live on a different part from its numbered channels.
            for(int p=0;;++p) {
                OIIO::ImageSpec candidate;
                if(!in->seek_subimage(p,0,candidate))break;
                for(const auto& family:detail::crypto_names(candidate))crypto_families.push_back(family);
                crypto_parts.push_back(std::move(candidate));
            }
            std::sort(crypto_families.begin(),crypto_families.end());
            crypto_families.erase(std::unique(crypto_families.begin(),crypto_families.end()),crypto_families.end());
        }
        const bool can_auto_opacity=automatic_exr_selection && detail::auto_deep_opacity_allowed(job.options) && crypto_families.empty();
        for(int p=0;;++p) {
            OIIO::ImageSpec scanned;
            if(deferred_spec) {
                if(p!=0)break;
                scanned=*deferred_spec;
            } else if(can_auto_crypto?std::size_t(p)>=crypto_parts.size():!in->seek_subimage(p,0,scanned))break;
            const auto& candidate=can_auto_crypto?crypto_parts[p]:scanned;
            if(!data && job.options.input_space=="auto" && p>0 && (container_icc || candidate.find_attribute("ICCProfile")))
                throw Failure("colour_input_unsupported","automatic ICC supports a single flat image, not multipart/multiframe input");
            const bool supported_cmyk=job.options.input_space=="auto" && candidate.find_attribute("ICCProfile") &&
                ((input_format=="tiff" && candidate.get_string_attribute("tiff:ColorSpace")=="CMYK") ||
                 (input_format=="jpeg" && !candidate.get_string_attribute("jpeg:ColorSpace").empty()));
            if(!data && detail::separated_colour(candidate) && !supported_cmyk)
                throw Failure("colour_input_unsupported","CMYK/separated input requires an external profile-aware conversion to RGB; input_space cannot undo decoder conversion");
            ++part_count;
            auto opacity_group=can_auto_opacity?detail::deep_opacity_candidate(candidate):std::optional<detail::Candidate>{};
            auto groups=opacity_group?std::vector<detail::Candidate>{*opacity_group}:
                candidate.deep && job.options.deep_mode=="flatten"?detail::deep_colour_candidates(candidate):
                can_auto_crypto?detail::classify(candidate,crypto_families):detail::classify(candidate);
            for(const auto& group:groups)r["selection"]["candidates"].push_back(detail::candidate_json(candidate,group,p));
            const bool matches_part=(job.options.part<0 || p==job.options.part) &&
                (job.options.part_name.empty() || candidate.get_string_attribute("oiio:subimagename")==job.options.part_name);
            if(matches_part){part_exists=true;has_deep=has_deep || candidate.deep;}
            if(crypto) {
                if(matches_part && explicit_part) {
                    if(crypto_part>=0)throw Failure("ambiguous_parts","multiple parts match the requested part name");
                    crypto_part=p;
                }
                crypto_parts.push_back(std::move(scanned));continue;
            }
            if(!matches_part)continue;
            if(opacity_group)opacity_choices.push_back({p,candidate,std::move(*opacity_group)});
            std::vector<detail::Candidate> eligible;
            for(const auto& group:groups) {
                bool literal=data && std::any_of(group.channels.begin(),group.channels.end(),[&](int c){return candidate.channelnames[c]==job.options.channels;});
                if(!job.options.channels.empty() && group.group!=job.options.channels && !literal)continue;
                matched_group=true;has_data=has_data || group.kind=="data";
                if(data && group.kind!="deep") {
                    auto chosen=detail::data_candidate(candidate,group,job.options.channels,mapping);
                    eligible.push_back(chosen);all_choices.push_back({p,candidate,std::move(chosen)});
                } else if(!data && (group.kind=="colour" || group.kind=="grey")) {
                    eligible.push_back(group);all_choices.push_back({p,candidate,group});
                }
            }
            // Prefer root RGB within a part. Other parts still participate in
            // ambiguity checks; do not silently skip a part with several groups.
            if(job.options.channels.empty()) {
                bool primary=job.options.selection_policy=="primary" && std::any_of(eligible.begin(),eligible.end(),[&](const auto& c){return detail::is_primary(candidate,c);});
                if(primary)eligible.erase(std::remove_if(eligible.begin(),eligible.end(),[&](const auto& c){return !detail::is_primary(candidate,c);}),eligible.end());
                else {
                    auto root=std::find_if(eligible.begin(),eligible.end(),[](const auto& c){return c.group=="RGB";});
                    if(root!=eligible.end()){auto chosen=*root;eligible={std::move(chosen)};}
                }
            }
            for(const auto& group:eligible)choices.push_back({p,candidate,group});
        }
        bool preferred_object=false;
        if(can_auto_crypto && choices.empty() && !has_deep && !crypto_families.empty()) {
            auto family=crypto_families.begin();
            if(crypto_families.size()>1) {
                const auto end=crypto_families.end();
                if(use_auto_exr_preferences)family=std::find_if(family,end,detail::is_object_crypto_family);
                if(!use_auto_exr_preferences || family==end || std::any_of(family+1,end,detail::is_object_crypto_family))
                    throw selection_failure("ambiguous_channels","multiple Cryptomatte families; specify visualization and channels");
                preferred_object=true;
            }
            crypto_family=*family;crypto=true;data=true;
        }
        if(automatic)mapping.mode=crypto?detail::DataMode::cryptomatte:detail::DataMode::colour;
        if(crypto && part_exists) {
            try {crypto_layout=detail::crypto_layout(std::move(crypto_parts),crypto_family,crypto_part);}
            catch(const Failure& e){warn_unresolved(e.code);throw;}
            const auto& first=crypto_layout->layers.front();
            const auto& first_spec=crypto_layout->parts.at(first.part);
            const auto reason=preferred_object?"automatic Cryptomatte coverage overview for the object family":
                automatic?"automatic Cryptomatte coverage overview":"explicit Cryptomatte coverage overview";
            detail::Candidate group{crypto_family,"data",reason,first.channels};
            all_choices.push_back({first.part,first_spec,group});
            choices.push_back({first.part,first_spec,std::move(group)});
        }
        crypto_parts.clear();
        if(job.options.channels.empty() && job.options.selection_policy=="primary" &&
           std::any_of(choices.begin(),choices.end(),[](const auto& c){return detail::is_primary(c.spec,c.candidate);}))
            choices.erase(std::remove_if(choices.begin(),choices.end(),[](const auto& c){return !detail::is_primary(c.spec,c.candidate);}),choices.end());
        else if(use_auto_exr_preferences && choices.size()>1) {
            auto auxiliary=[](const auto& choice){return detail::is_auxiliary_aov(choice.spec,choice.candidate);};
            const auto root=std::find_if_not(choices.begin(),choices.end(),auxiliary);
            if(root!=choices.end() && detail::is_root_rgb(root->spec,root->candidate) && std::all_of(root+1,choices.end(),auxiliary)) {
                auto chosen=std::move(*root);
                chosen.candidate.reason="unique unprefixed RGB group among auxiliary AOVs";
                choices.clear();
                choices.push_back(std::move(chosen));
            }
        }
        if(choices.empty() && opacity_choices.size()==1)choices.push_back(opacity_choices.front());
        for(auto& choice:opacity_choices)all_choices.push_back(std::move(choice));
        opacity_choices.clear();
        Json request=detail::selection_request(job);
        auto pin=impl_->sequences.find(job.sequence_id);
        auto describe=[&](const Choice& choice) {
            auto value=detail::candidate_json(choice.spec,choice.candidate,choice.part);
            if(crypto_layout)value["channels"]=crypto_layout->channel_names;
            return value;
        };
        auto key=[&](const Choice& choice) {
            auto value=describe(choice);
            // Named parts may move in the file without changing their identity.
            if(!value["part_name"].get<std::string>().empty())value.erase("part");
            value.erase("reason");value.erase("primary");
            if(choice.spec.deep) {
                try{value["deep"]=detail::deep_selection(choice.spec,choice.candidate).identity();}
                catch(const detail::DeepFailure&){value["deep"]=nullptr;}
            }
            return value;
        };
        if(!job.sequence_id.empty() && pin!=impl_->sequences.end()) {
            r["selection"]["lock_status"]="reused";r["selection"]["locked"]=pin->second.key;
            if(request!=pin->second.request)throw selection_failure("sequence_selection_conflict","selection options differ within sequence_id");
            choices.clear();
            if(pin->second.named || part_count==1)
                for(const auto& choice:all_choices)if(key(choice)==pin->second.key)choices.push_back(choice);
            if(choices.size()!=1)throw selection_failure("sequence_selection_changed","locked part/group/channel mapping is missing or ambiguous; no fallback");
        }
        if(!part_exists)throw selection_failure("part_not_found","requested part does not exist");
        if(choices.empty()) {
            if(has_deep)throw selection_failure(job.options.deep_mode=="flatten"?"deep_layout_unsupported":"deep_requires_flattening","Deep data requires an explicit supported colour mapping and flatten mode");
            if(has_data)throw selection_failure("visualization_required","data AOV requires dedicated visualization; colour selection cannot override it");
            if(!job.options.channels.empty() && !matched_group)throw Failure("channels_not_found","requested channel group does not exist");
            throw selection_failure("ambiguous_channels","no recognized colour or luminance layout; inspect candidates");
        }
        // Any reused lock has already resolved to exactly one choice or failed.
        std::size_t chosen_index=0;
        if(choices.size()!=1) {
            if(!automatic_exr_selection || crypto || std::any_of(choices.begin(),choices.end(),[](const auto& c){return c.spec.deep;})) {
                const bool same=std::all_of(choices.begin(),choices.end(),[&](const auto& c){return c.part==choices[0].part;});
                throw selection_failure(same?"ambiguous_channels":"ambiguous_parts","multiple colour candidates; specify part and/or channels");
            }
            auto is_root=[](const auto& c){return detail::is_root_rgb(c.spec,c.candidate);};
            const auto root=std::find_if(choices.begin(),choices.end(),is_root);
            const bool unique_root=root!=choices.end() && std::none_of(root+1,choices.end(),is_root);
            if(unique_root)chosen_index=std::size_t(root-choices.begin());
            choices[chosen_index].candidate.reason=unique_root?"automatic fallback: unique unprefixed RGB group among multiple candidates":
                "automatic fallback: first eligible colour or luminance group among multiple candidates";
        }
        auto chosen=std::move(choices[chosen_index]);const Json chosen_key=key(chosen);
        r["selection"]["chosen"]=describe(chosen);
        part=chosen.part;spec=std::move(chosen.spec);channels=chosen.candidate.channels;
        std::optional<detail::DeepSelection> deep;
        if(spec.deep)deep=detail::deep_selection(spec,chosen.candidate);
        const bool opacity=deep && deep->opacity;
        const bool transparent=job.options.background=="transparent";
        const bool white_background=!opacity && job.options.background=="white";
        if(spec.width<1 || spec.height<1 || spec.depth!=1 || spec.full_width<1 || spec.full_height<1)
            throw Failure("invalid_dimensions","unsupported image dimensions");
        if(crypto_layout)r["cryptomatte"]=crypto_layout->info();
        if(!job.sequence_id.empty() && pin==impl_->sequences.end()) {
            bool named=!spec.get_string_attribute("oiio:subimagename").empty();
            if(!named && part_count!=1)throw selection_failure("sequence_part_identity_required","sequence selection requires unique named parts for multipart files");
            impl_->sequences.emplace(job.sequence_id,Impl::Pin{chosen_key,request,named});
            r["selection"]["lock_status"]="created";r["selection"]["locked"]=chosen_key;
        }
        if(choices.size()>1)r["warnings"].push_back(std::string(detail::exr_auto_fallback)+"selected_part="+std::to_string(part)+
            " selected_group="+Json(chosen.candidate.group).dump(-1,' ',true,Json::error_handler_t::replace)+
            " candidate_count="+std::to_string(choices.size()));
        if(opacity)r["warnings"].push_back(std::string(detail::exr_auto_deep_opacity)+"selected_part="+std::to_string(part)+" preview=grayscale_coverage");
        automatic_exr_selection=false;
        r["source"]=spec_json(spec,part);
        if(psd)r["source"]["compression"]=psd_compression_name(psd->compression);
        if(deep)r["deep"]={{"mode","flatten"},{"policy",opacity?"deep-opacity-sweep-v1":"deep-colour-sweep-v1"},{"mapping",deep->identity()},
            {"sample_limit",job.options.deep_samples_per_pixel},{"buffer_limit_bytes",job.options.max_decode_mib*1024ULL*1024ULL},
            {"samples",0},{"chunks",0},{"peak_buffer_bytes",0}};
        r["selected_channels"]=r["selection"]["chosen"]["channels"];
        r["timings_ms"]["open_select"]=ms(tick);
        // Metadata snapshots can own independent ICC byte copies. Release
        // unselected candidates before admission and never propagate a source
        // profile onto the CMS/OCIO-converted RGB pixels.
        all_choices.clear();choices.clear();
        if(psd_profile)spec.extra_attribs.push_back(std::move(*psd_profile));
        bool all_skip=!job.outputs.empty();
        for(const auto& output:job.outputs) {
            if(output.existing!="skip"){all_skip=false;break;}
            try {if(!detail::existing_target(fs::u8path(output.path),source_path)){all_skip=false;break;}}
            catch(const Failure&){all_skip=false;break;}
        }
        if(all_skip) {
            verify_source();
            if(in)in->close();
            for(const auto& output:job.outputs)r["outputs"].push_back({{"path",output.path},{"status","skipped"},{"reason","output_exists"},{"existing_policy","skip"}});
            r["status"]="skipped";r["ok"]=true;r["timings_ms"]["total"]=ms(started);return r;
        }
        auto input_plan=detail::channel_plan(spec,channels,data);
        const bool cmyk=!data && detail::separated_colour(spec);
        const bool cmyk_jpeg=cmyk && input_format=="jpeg";
        OIIO::ImageSpec raw_cmyk;
        if(cmyk) {
            raw_cmyk=spec;raw_cmyk.nchannels=4;raw_cmyk.channelnames={"C","M","Y","K"};raw_cmyk.alpha_channel=-1;
            raw_cmyk.erase_attribute("ICCProfile");
            input_plan=detail::channel_plan(raw_cmyk,{0,1,2,3},false);
        }
        const bool icc_format=psd || input_format=="png" || input_format=="jpeg" || input_format=="tiff" || input_format=="webp";
        const bool embedded_icc=container_icc || spec.find_attribute("ICCProfile");
        const bool use_icc=!data && !deep && icc_format && job.options.input_space=="auto" && embedded_icc;
        if(crypto)input_plan.pixel_bytes=detail::crypto_source_pixel_bytes(*crypto_layout);
        std::optional<detail::SampledIdPlan> sampled;
        if(mapping.mode==detail::DataMode::id) {
            int dw=spec.full_width,dh=spec.full_height;auto orientation=spec.get_int_attribute("Orientation",1);
            if(orientation>=5 && orientation<=8)std::swap(dw,dh);
            std::vector<std::pair<int,int>> sizes;
            for(const auto& out:job.outputs) {
                double scale=std::min({double(out.width)/dw,double(out.height)/dh,1.0});
                sizes.emplace_back(std::max(1,int(std::lround(dw*scale))),std::max(1,int(std::lround(dh*scale))));
            }
            sampled=detail::sampled_id_plan(spec,input_format,channels,mapping,sizes);
            if(sampled)r["source_read"]={{"mode","sampled_blocks"},{"grid",{sampled->x.size(),sampled->y.size()}},
                {"block",{sampled->block_width,sampled->block_height}},{"calls",sampled->x_blocks.size()*sampled->y_blocks.size()},{"buffer_bytes",sampled->peak_bytes}};
        }
        // Decide native storage from metadata before decode admission. The
        // pinned built-in colour contract is checked after admission, before IO.
        std::string config_name=job.options.ocio_config;
        const char* config_basis="explicit";
        if(config_name.empty()) {
            const bool standalone_icc=use_icc && !cmyk && part_count==1 && spec.depth==1 &&
                job.options.display.empty() && job.options.view.empty();
            if(!standalone_icc) {
                if(const char* environment=std::getenv("OCIO"))config_name=environment;
            }
            config_basis=config_name.empty()?"builtin":"environment";
            if(config_name.empty())config_name="ocio://default";
        }
        std::string requested_input=job.options.input_space;
        if(requested_input=="auto") {
            requested_input=spec.get_string_attribute("oiio:ColorSpace");
            if(requested_input.empty())requested_input="sRGB";
        }
        const bool plain_rgb=spec.nchannels==3 && spec.alpha_channel==-1 &&
            spec.channelnames==std::vector<std::string>({"R","G","B"}) && channels==std::vector<int>({0,1,2});
        const bool plain_rgba=spec.nchannels==4 && spec.alpha_channel==3 &&
            spec.channelnames==std::vector<std::string>({"R","G","B","A"}) && channels==std::vector<int>({0,1,2,3});
        const bool straight_alpha=spec.get_int_attribute("oiio:UnassociatedAlpha",0)!=0;
        const auto colour_plan=detail::colour_plan(spec,input_format,
            !impl_->control.reference_colour && !data && !deep && !cmyk &&
            job.options.preset=="balanced" && config_name=="ocio://default" && job.options.display.empty(),
            plain_rgb || (plain_rgba && straight_alpha),embedded_icc,use_icc,requested_input);
        const bool fast_srgb=colour_plan.route==detail::ColourPlan::Route::srgb8;
        const bool integer_linear=colour_plan.route==detail::ColourPlan::Route::integer_linear;
#ifdef THUMBGEN_PNG_SCANLINE
        // Reject small sources before entering the metadata/header helper.
        // Positive int dimensions multiply safely after widening to uint64.
        const bool scanline_png=integer_linear && spec.width>0 && spec.height>0 &&
            std::uint64_t(spec.width)*std::uint64_t(spec.height)>=detail::png_scanline_min_pixels &&
            detail::png_scanline_eligible(source_path,spec,input_format,colour_plan);
#else
        const bool scanline_png=false;
#endif
        bool c2_active=false;
        std::size_t c2_workspace_bytes=0;
        std::vector<std::pair<int,int>> c2_sizes;
        std::vector<OIIO::ImageBuf> c2_previews;
        std::vector<double> c2_resize_ms;
        std::vector<std::exception_ptr> c2_output_errors;
        std::exception_ptr c2_preview_error;
        const detail::NativeReadPlan* bounded_source=nullptr;
        const auto cms_bytes=use_icc?detail::cms_reservation:0;
        const auto orientation=spec.get_int_attribute("Orientation",1);
        const bool transpose=orientation>=5 && orientation<=8;
        const bool shifted_window=spec.x || spec.y || spec.full_x || spec.full_y ||
            spec.width!=spec.full_width || spec.height!=spec.full_height;
        const bool large=std::uint64_t(spec.width)*spec.height>=8000000;
        const auto png=input_format=="png"?detail::plan_png_rows(source_path,*in,spec,decode_budget):detail::PngRowPlan{};
        const auto tiff=input_format=="tiff"?detail::plan_tiff_rows(source_path,spec,part,decode_budget):detail::TiffRowPlan{};
        std::optional<detail::ExrRowProbe> exr;
        std::optional<detail::CryptoRowProbe> crypto_rows;
        const bool native_gray=chosen.candidate.kind=="grey" &&
            ((spec.nchannels==1 && spec.alpha_channel==-1 && channels==std::vector<int>({0,0,0})) ||
             (spec.nchannels==2 && spec.alpha_channel==1 && channels==std::vector<int>({0,0,0,1})));
        auto source_codec_bytes=jpeg?jpeg->codec_bytes:other?other->fallback_codec_bytes:
            png.fallback_codec_bytes+tiff.fallback_codec_bytes;
        if(psd) {
            source_codec_bytes=detail::checked_bytes_add(psd->read.retained_bytes,psd->read.codec_bytes);
            source_codec_bytes=detail::checked_bytes_add(source_codec_bytes,
                detail::checked_bytes_mul(spec.width,psd->read.pixel_bytes));
        }
#ifdef THUMBGEN_C2_PNG_STREAM
        // A second output must allocate only after the first finishes/commits.
        // Its streaming consumer would need retired source rows: fall back
        // structurally before admission instead of buffering or redecoding.
        // A single output may defer resize errors until its original policy check.
        // Execution and admission share the same bounded buffer envelope.
        const bool c2_png=scanline_png || (integer_linear && spec.format==OIIO::TypeDesc::UINT8 &&
            std::uint64_t(spec.width)*spec.height>=detail::png_scanline_min_pixels && detail::png_scanline_eligible(source_path,spec,input_format,colour_plan,true));
        if(c2_png && spec.width<=65536 && spec.height<=65536 && job.outputs.size()==1 &&
           detail::c2_png_metadata_eligible(source_path,spec)) {
            bool c2_small_outputs=true;
            int c2_largest_w=0,c2_largest_h=0;
            for(const auto& output:job.outputs){
                double scale=std::min({double(output.width)/spec.width,double(output.height)/spec.height,1.0});
                int w=std::max(1,int(std::lround(spec.width*scale))),h=std::max(1,int(std::lround(spec.height*scale)));
                if(std::uint64_t(w)*h>960ULL*960 || w>=spec.width || h>=spec.height)c2_small_outputs=false;
                c2_sizes.emplace_back(w,h);
                if(std::uint64_t(w)*h>std::uint64_t(c2_largest_w)*c2_largest_h){c2_largest_w=w;c2_largest_h=h;}
            }
            if(c2_small_outputs){
                const auto memory=detail::c2_memory(spec.width,spec.height,spec.nchannels,c2_largest_w,c2_largest_h,cms_bytes);
                if(detail::checked_bytes_add(memory.dynamic(),source_codec_bytes)<=decode_budget){
                    c2_active=detail::C2Resize::workspace_plan(spec.width,spec.height,spec.nchannels,c2_sizes,c2_workspace_bytes);
                }
            }
        }
#endif
        if(!c2_active && (!data || crypto) && !deep && !impl_->control.reference_colour && job.options.preset=="balanced" &&
           orientation>=1 && orientation<=8 && !job.outputs.empty() && job.outputs.size()<=2 &&
           spec.full_width<=65536 && spec.full_height<=65536) {
            const detail::NativeReadPlan* candidate=nullptr;
            if(crypto) {
                if(input_format=="openexr" && spec.width<=65536 && spec.height<=65536) {
                    try {crypto_rows=detail::probe_crypto_rows(job.input,*crypto_layout,mapping.invalid,job.options.threads);}
                    catch(...){verify_source();throw;}
                    if(crypto_rows)candidate=&crypto_rows->read;
                }
            } else if(input_format=="openexr" && (large || shifted_window)) {
                exr=detail::probe_exr_rows(job.input,spec,part,channels);
                if(exr)candidate=&exr->read;
            } else if(!shifted_window && large) {
                const bool rgb=plain_rgb || plain_rgba;
                if(jpeg && (rgb || native_gray) && colour_plan.bounded_options)candidate=&jpeg->read;
                else if(png.read.open && (rgb || native_gray))candidate=&png.read;
                else if(tiff.read.open && (rgb || native_gray))candidate=&tiff.read;
                else if(deferred_other && rgb)candidate=&other->read;
                else if(psd && rgb && colour_plan.bounded_options)candidate=&psd->read;
            }
            c2_sizes.clear();
            if(candidate && candidate->open) {
                for(const auto& output:job.outputs)
                    c2_sizes.push_back(detail::fit_preview(spec.full_width,spec.full_height,
                        transpose?output.height:output.width,transpose?output.width:output.height));
                const auto components=crypto?4u:unsigned(channels.size());
                if(detail::C2Resize::workspace_plan(spec.full_width,spec.full_height,components,
                       c2_sizes,c2_workspace_bytes,detail::bounded_sampler_limit) &&
                   detail::bounded_total(detail::bounded_read_memory(spec.full_width,spec.full_height,components,
                       candidate->pixel_bytes,candidate->retained_bytes,candidate->codec_bytes,cms_bytes,
                       c2_workspace_bytes,c2_sizes,crypto))<=decode_budget) {
                    bounded_source=candidate;
                    source_codec_bytes=candidate->codec_bytes;
                }
            }
            if(!bounded_source){exr.reset();crypto_rows.reset();c2_sizes.clear();}
            else if(crypto_rows) {
                // The admitted adapter owns the decoder and its reservations.
                in.reset();
                verify_source();
            }
        }
        const bool streaming=c2_active || bounded_source;
        const bool bounded_gray=bounded_source && native_gray;
        // Noninterlaced PNG still checks its row scratch and decoded raster
        // individually. The scheduler charges both, including for small images.
        if(!streaming && source_codec_bytes && (input_format!="png" || png.retains_frame)) {
            // The complete-image plugin retains late APP entries during
            // multiscan decode. Reserve a node for every possible segment.
            if(jpeg && jpeg->multiscan)source_codec_bytes=detail::checked_bytes_add(source_codec_bytes,detail::checked_bytes_mul(stamp.size,32));
            auto pixel_bytes=integer_linear?channels.size()*(colour_plan.sample_bytes+2*sizeof(float)):
                fast_srgb?channels.size():input_plan.pixel_bytes;
            // PSD's reference route holds the float raster and its packed
            // colour copy. Reorientation may briefly retain a third raster.
            if(psd)pixel_bytes*=orientation==1?2:3;
            const auto full_source=sampled?sampled->peak_bytes:
                detail::checked_bytes_mul(std::uint64_t(spec.width)*spec.height,pixel_bytes);
            if(detail::checked_bytes_add(detail::checked_bytes_add(full_source,source_codec_bytes),cms_bytes)>decode_budget)
                throw Failure("decode_limit_exceeded","source and decoder scratch exceed decode budget");
        }
        if(impl_->control.planned) {
            auto span=std::minmax_element(channels.begin(),channels.end());
            int display_width=spec.full_width,display_height=spec.full_height;
            if(transpose)std::swap(display_width,display_height);
            int largest_w=1,largest_h=1;std::uint64_t largest_pixels=0;
            for(const auto& out:job.outputs) {
                double scale=std::min({double(out.width)/display_width,double(out.height)/display_height,1.0});
                int w=std::max(1,int(std::lround(display_width*scale))),h=std::max(1,int(std::lround(display_height*scale)));
                auto pixels=std::uint64_t(w)*std::uint64_t(h);
                if(pixels>largest_pixels){largest_pixels=pixels;largest_w=w;largest_h=h;}
            }
            Json plan{{"base",r},{"source_stamp",{{"identity",stamp.identity},{"size",stamp.size},
                {"modified_seconds",stamp.modified_seconds},{"modified_fraction",stamp.modified_fraction}}},
                {"footprint",{{"data_width",spec.width},{"data_height",spec.height},
                    {"display_width",display_width},{"display_height",display_height},
                    {"channel_span",cmyk?4:*span.second-*span.first+1},{"selected_channels",data || deep?4:channels.size()},
                    {"source_sample_bytes",bounded_gray?spec.format.size():colour_plan.linear()?colour_plan.sample_bytes:input_plan.sample_bytes},
                    {"source_pixel_bytes",bounded_gray?bounded_source->pixel_bytes:colour_plan.linear()?channels.size()*colour_plan.sample_bytes:input_plan.pixel_bytes},
                    {"source_buffer_bytes",sampled?sampled->peak_bytes:0},
                    {"deep_buffer_bytes",deep?job.options.max_decode_mib*1024ULL*1024ULL:0},
                    {"cms_buffer_bytes",cms_bytes},
                    {"native_categorical",categorical},{"srgb8",fast_srgb},{"integer_linear",integer_linear},{"c2_stream",c2_active},
                    {"source_codec_bytes",source_codec_bytes},
                    {"bounded_read",bounded_source?Json{{"pixel_bytes",bounded_source->pixel_bytes},{"retained_bytes",bounded_source->retained_bytes},
                        {"transpose",transpose}}:Json()},
                    {"output_width",largest_w},{"output_height",largest_h},{"threads",job.options.threads}}},
                {"sequence_pin",sequence_lock(job.sequence_id)}};
            impl_->control.planned(job,plan);
            verify_source();
        }
        TG_EXR_TICK(config_setup_tick);
        OIIO::ColorConfig* config=nullptr;
        std::string working_space,input_space,output_space;
        std::string display=job.options.display,view=job.options.view;
        if(!data && !opacity) {
            stage="colour";
            if(embedded_icc && job.options.input_space=="auto" && !use_icc)
                throw Failure("colour_input_unsupported","ICC is unsupported on this input format or Deep input");
            if(embedded_icc && !use_icc)
                r["warnings"].push_back("embedded ICC profile bypassed by explicit input_space; no ICC transform or profile validation performed");
            r["colour"]={{"ocio_config",config_name},{"config_basis",config_basis},
                {"input_requested",job.options.input_space},{"display",job.options.display},{"view",job.options.view}};
            TG_EXR_TICK(config_lookup_tick);
#if defined(THUMBGEN_EXR_PROFILE) && THUMBGEN_EXR_PROFILE
            const bool reused_config=impl_->configs.find(config_name)!=impl_->configs.end();
#endif
            auto& config_entry=impl_->config(config_name);
            config=&config_entry.colour;
#if defined(THUMBGEN_EXR_PROFILE) && THUMBGEN_EXR_PROFILE
            profile.add(reused_config?"exr_ocio_config_reuse_ms":"exr_ocio_config_create_ms",config_lookup_tick);
#endif
            auto space=[&](const std::string& name) {
                if(config->getColorSpaceIndex(name)<0)
                    throw Failure("colour_space_not_found","colour space or role not found: "+name);
                return std::string(config->resolve(name));
            };
            const auto roles=config->getRoles();
            if(std::find(roles.begin(),roles.end(),"scene_linear")==roles.end())
                throw Failure("colour_working_space_missing","OCIO config must define the scene_linear role");
            working_space=space("scene_linear");
            if(!config->isColorSpaceLinear(working_space))
                throw Failure("colour_working_space_invalid","scene_linear role must use a linear colour space");
            const bool custom_exr=input_format=="openexr" && config_name!="ocio://default";
            std::string from=job.options.input_space,basis="explicit";
            if(use_icc) {
                if(config_entry.icc_bridge.empty())config_entry.icc_bridge=resolve_icc_bridge(*config,config_name);
                from=config_entry.icc_bridge;basis="embedded_icc";
            } else if(from=="auto") {
                from=spec.get_string_attribute("oiio:ColorSpace");basis="metadata";
                if(from.empty()) {
                    auto ext=fs::u8path(job.input).extension().u8string();
                    std::transform(ext.begin(),ext.end(),ext.begin(),[](unsigned char c){return char(std::tolower(c));});
                    from=input_format=="openexr"||input_format=="hdr"||ext==".exr"||ext==".hdr"?"linear":"sRGB";basis="format_assumption";
                    if(custom_exr && config->getColorSpaceIndex(from)<0) {
                        from="scene_linear";
                        r["warnings"].push_back("untagged EXR input assumed to use the scene_linear role ("+working_space+
                            ") because linear is unavailable; override with input_space");
                    } else r["warnings"].push_back("input colour space assumed from format; override with input_space");
                }
            }
            input_space=space(from);
            if(deep && (!config->isColorSpaceLinear(input_space) || spec.get_int_attribute("oiio:UnassociatedAlpha",0)))
                throw Failure("deep_colour_unsupported","Deep flattening requires associated samples in a verified linear input space");
            if(display.empty()) {
                if(custom_exr && config->getColorSpaceIndex("sRGB")<0) {
                    const auto* default_display=config->getDefaultDisplayName();
                    if(!default_display || !*default_display)
                        throw Failure("colour_display_not_found","OCIO config has no default display");
                    display=default_display;
                    // The display processor receives working-space pixels after resize.
                    const auto* default_view=config->getDefaultViewName(display,working_space);
                    if(!default_view || !*default_view)
                        throw Failure("colour_view_not_found","OCIO config has no default view for display: "+display);
                    view=default_view;
                } else output_space=use_icc && config->getColorSpaceIndex("sRGB")<0?input_space:space("sRGB");
            } else {
                const auto displays=config->getDisplayNames();
                if(std::find(displays.begin(),displays.end(),display)==displays.end())
                    throw Failure("colour_display_not_found","display not found: "+display);
                const auto views=config->getViewNames(display);
                if(std::find(views.begin(),views.end(),view)==views.end())
                    throw Failure("colour_view_not_found","view not found: "+view);
            }
            r["colour"]={{"input_space",input_space},{"input_requested",from},{"basis",basis},
                {"working_space",working_space},{"output_space",output_space},{"ocio_config",config->configname()},
                {"config_basis",config_basis},{"display",display},{"view",view}};
            // The standard scene-sRGB bridge has linear Rec.709 primaries.
            // Custom configs, cropped windows and non-colour inputs keep
            // the reference path. Selection is already settled above.
            if(colour_plan.linear()) {
                if(config_name!="ocio://default" || (!integer_linear && config->get_color_interop_id(input_space)!="srgb_rec709_scene") ||
                   config->get_color_interop_id(output_space)!="srgb_rec709_scene")
                    throw Failure("colour_failed","standard sRGB fast-path colour contract changed");
                bool found=false;
                for(int i=0;i<config->getNumColorSpaces();++i) {
                    std::string name(config->getColorSpaceNameByIndex(i));
                    if(config->get_color_interop_id(name)=="lin_rec709_scene" && config->isColorSpaceLinear(name)) {
                        working_space=name;found=true;break;
                    }
                }
                if(!found)throw Failure("colour_space_not_found","standard linear Rec.709 space is unavailable");
            }
            r["colour"]["working_space"]=working_space;
            r["colour"]["processing"]=c2_active?"integer-linear-stream-v1":colour_plan.processing();
            if(!bounded_source && !colour_plan.fallback.empty())r["colour"]["fallback_reason"]=colour_plan.fallback;
            if(use_icc)r["colour"]["icc"]={{"engine","LittleCMS2 2.20"},{"intent","relative_colorimetric"},{"black_point_compensation",false},
                {"model",cmyk?"CMYK":chosen.candidate.kind=="grey"?"Gray":"RGB"},
                {"bridge","srgb_rec709_scene"},{"profile_limit_bytes",detail::icc_profile_limit},{"cms_limit_bytes",detail::cms_memory_limit},
                {"reservation_bytes",detail::cms_reservation},{"peak_bytes",0}};
        } else {
            const auto mode=opacity?"deep_opacity":crypto?"cryptomatte":job.options.visualization;
            r["colour"]={{"input_space","data"},{"input_requested",mode},{"basis","data_visualization"},
                {"working_space","display-referred"},{"output_space","sRGB"},{"ocio_config",""},{"config_basis","none"},{"display",""},{"view",""}};
            if(!opacity)r["visualization"]={{"mode",mode},{"policy","v1"},{"range",mapping.mode==detail::DataMode::id || crypto?Json::array():Json::array({mapping.minimum,mapping.maximum})},
                {"invalid_values",job.options.invalid_values},{"invalid_pixels",0},{"clipped_components",0}};
        }
        TG_EXR_TOCK(config_setup_tick,"exr_ocio_setup_ms");
        auto report_data_metrics=[&](const detail::DataStats& statistics,std::size_t bytes,double decode_ms,double mapping_ms) {
            r["decoded_mib"]=double(bytes)/1048576;
            r["timings_ms"]["decode"]=decode_ms;r["timings_ms"]["visualization"]=mapping_ms;
            r["visualization"]["invalid_pixels"]=statistics.invalid_pixels;
            r["visualization"]["clipped_components"]=statistics.clipped_components;
            if(statistics.invalid_pixels)r["warnings"].push_back("data visualization replaced "+std::to_string(statistics.invalid_pixels)+" invalid pixels using "+job.options.invalid_values);
        };
        auto report_invalid_data=[&](const detail::InvalidDataValues& error) {
            if(in)in->close();
            verify_source();
            r["visualization"]["invalid_pixels"]=error.statistics.invalid_pixels;
            r["visualization"]["clipped_components"]=error.statistics.clipped_components;
            throw Failure("data_invalid_value",error.what());
        };
        OIIO::ImageBuf working;
        detail::DataImage data_image;
        std::vector<int> order;
        // ImageBuf may wrap caller-owned storage. Keep the colour source alive
        // throughout all outputs, as in the original colour conversion path.
        std::vector<float> pixels;
#if defined(THUMBGEN_EXR_NOZERO) && THUMBGEN_EXR_NOZERO
        // Same job-wide lifetime as the reference pixels vector: NOZERO does
        // not also test an early-free policy or an application-buffer view.
        std::unique_ptr<float[]> exr_pixels;
#endif
        detail::DeepImage deep_image;
        if((jpeg || deferred_other) && !bounded_source){
            jpeg.reset();
            open_input();
            OIIO::ImageSpec reopened;
            if(!in->seek_subimage(part,0,reopened) || reopened.width!=spec.width || reopened.height!=spec.height ||
               reopened.channelnames!=spec.channelnames || reopened.format!=spec.format ||
               reopened.get_int_attribute("Orientation",1)!=orientation ||
               reopened.get_int_attribute("oiio:UnassociatedAlpha",0)!=int(straight_alpha))
                throw Failure("decode_failed","source layout changed after admission");
            // Keep plugin metadata for the complete-image path.
            spec=std::move(reopened);
        }
        if(integer_linear && use_icc) {
            const auto* profile=spec.find_attribute("ICCProfile");detail::CmsStats stats;
            try {
                if(!profile)throw detail::CmsFailure("missing ICC profile after admission");
                {detail::CmsInput validate(profile->data(),std::size_t(profile->datasize()),detail::CmsModel::rgb,stats);}
                if(stats.live)throw detail::CmsFailure("CMS allocation ledger did not return to zero");
            } catch(const detail::CmsFailure& e){throw Failure("colour_input_unsupported",e.what());}
            r["colour"]["icc"]["engine"]="skcms";r["colour"]["icc"]["peak_bytes"]=stats.peak;
        }
        if(streaming) {
            stage=crypto_rows?"visualization":"decode";
            order=channels;
            const int components=crypto_rows?4:int(channels.size());
            double decode_ms=0,colour_ms=0;
            try {
                detail::CmsStats stats;
                std::unique_ptr<detail::CmsInput> cms;
                if(use_icc && !integer_linear){
                    const auto* profile=spec.find_attribute("ICCProfile");
                    if(!profile)throw detail::CmsFailure("missing or invalid embedded ICC profile");
                    cms=std::make_unique<detail::CmsInput>(profile->data(),std::size_t(profile->datasize()),
                        bounded_gray?detail::CmsModel::grey:detail::CmsModel::rgb,stats);
                }
                OIIO::ColorProcessorHandle processor;
                if(!crypto_rows && !colour_plan.linear() && input_space!=working_space) {
                    processor=config->createColorProcessor(input_space,working_space);
                    if(!processor)throw Failure("colour_failed","failed to create the bounded colour processor");
                }
                auto open_tick=Clock::now();
                if((exr || (bounded_source && input_format=="tiff")) && in)in.reset();
                auto native=bounded_source?bounded_source->open():nullptr;
                decode_ms+=ms(open_tick);
                const auto pixel_bytes=bounded_source?bounded_source->pixel_bytes:spec.nchannels*colour_plan.sample_bytes;
                const auto row_width=spec.full_width,row_height=spec.full_height;
                std::optional<detail::C2PngRows> rows;
                if(!crypto_rows)rows.emplace(row_width,row_height,components,pixel_bytes,
                    [&](int first,int last,void* destination){
                        detail::output_fault("read",std::size_t(first));
                        auto start=Clock::now();
                        if(native)native->read(first,last,destination);
                        else if(!in->read_scanlines(part,0,first,last,0,0,spec.nchannels,spec.format,destination))
                            throw Failure("decode_failed",in->geterror());
                        decode_ms+=ms(start);
                    },
                    [&](const void* source,float* out,std::size_t count){
                        auto start=Clock::now();
                        if(exr)detail::exr_rows_to_linear(*exr,processor,source,out,count);
                        else if(integer_linear)colour_plan.transform(source,out,count,components);
                        else if(fast_srgb) {
                            detail::c2_srgb8_to_linear(source,out,count*components);
                            if(components==4) {
                                const auto* bytes=static_cast<const unsigned char*>(source);
                                for(std::size_t i=0;i<count;++i) {
                                    auto* pixel=out+i*4;
                                    pixel[3]=float(bytes[i*4+3])*(1.f/255);
                                    for(int c=0;c<3;++c)pixel[c]*=pixel[3];
                                }
                            }
                        }
                        else {
                            if(bounded_gray) {
                                if(spec.format==OIIO::TypeDesc::UINT16)gray_rows_to_rgb<std::uint16_t>(source,out,count,components);
                                else gray_rows_to_rgb<std::uint8_t>(source,out,count,components);
                            } else if(!OIIO::convert_pixel_values(spec.format,source,OIIO::TypeDesc::FLOAT,out,int(count*components)))
                                throw Failure("decode_failed","cannot convert native colour block to float");
                            if(cms)cms->apply(out,count,components,components==4 && !straight_alpha);
                            detail::linearize_rows(processor,out,count,components,straight_alpha);
                        }
                        colour_ms+=ms(start);
                    });
                int crypto_next_row=0;
                auto read_crypto_through=[&](int y,float* row) {
                    while(crypto_next_row<=y) {
                        detail::output_fault("read",std::size_t(crypto_next_row));
                        native->read(crypto_next_row,crypto_next_row+1,row);
                        ++crypto_next_row;
                    }
                };
                std::exception_ptr source_error;
                try {
                    if(impl_->observer)impl_->observer("c2_allocate",job);
                    c2_previews.resize(c2_sizes.size());
                    c2_output_errors.resize(c2_sizes.size());
                    std::vector<float*> previews(c2_sizes.size());
                    for(std::size_t i=0;i<c2_sizes.size();++i) {
                        const auto [w,h]=c2_sizes[i];
                        try {
                            auto linear=(fast_srgb || crypto_rows)?OIIO::ImageSpec(w,h,components,OIIO::TypeDesc::FLOAT):spec;
                            if(crypto_rows)copy_preview_resolution(spec,linear);
                            linear.set_format(OIIO::TypeDesc::FLOAT);
                            linear.channelformats.clear();
                            linear.erase_attribute("ICCProfile");linear.attribute("oiio:UnassociatedAlpha",0);
                            linear.nchannels=components;linear.default_channel_names();
                            linear.alpha_channel=components==4?3:-1;linear.z_channel=-1;
                            linear.x=linear.y=linear.z=linear.full_x=linear.full_y=linear.full_z=0;
                            linear.width=linear.full_width=w;linear.height=linear.full_height=h;linear.depth=linear.full_depth=1;
                            detail::output_fault_index(i);
                            c2_previews[i]=detail::preview_storage(linear);
                            previews[i]=static_cast<float*>(c2_previews[i].localpixels());
                            if(!previews[i])throw std::bad_alloc();
                            detail::output_fault("resize",i);
                        } catch(...) {c2_output_errors[i]=std::current_exception();}
                    }
                    detail::C2Resize resize(row_width,row_height,components,c2_sizes,c2_workspace_bytes,&c2_output_errors);
                    detail::output_fault("invariant",0);
                    c2_resize_ms=resize.execute([&](int y,float* row){
                        try {
                            if(crypto_rows)read_crypto_through(y,row);
                            else rows->get(y,row);
                        }catch(...){source_error=std::current_exception();throw;}
                        detail::output_fault("resize_row",std::size_t(y));
                    },previews);
                } catch(const detail::C2PlanLimit&) {throw;}
                catch(const detail::C2ContractError&) {throw;}
                catch(const std::bad_alloc&) {
                    if(source_error)std::rethrow_exception(source_error);
                    c2_preview_error=std::make_exception_ptr(Failure("resize_failed","linear float resize failed"));
                    c2_previews.clear();
                }
                catch(...) {
                    if(source_error)std::rethrow_exception(source_error);
                    c2_preview_error=std::current_exception();
                    c2_previews.clear();
                }
                // Always complete the source once. Decode and colour errors
                // still take precedence over deferred output failures.
                if(rows)rows->finish();
                else if(crypto_next_row<row_height) {
                    std::vector<float> tail(std::size_t(row_width)*components);
                    read_crypto_through(row_height-1,tail.data());
                }
                auto finish_tick=Clock::now();
                if(native)native->finish();
                if(in)in->close();
                decode_ms+=ms(finish_tick);
                cms.reset();
                if(stats.live)throw detail::CmsFailure("CMS allocation ledger did not return to zero");
                if(use_icc && !integer_linear)r["colour"]["icc"]["peak_bytes"]=stats.peak;
                if(jpeg)jpeg->read.open={};
                if(crypto_rows) {
                    const auto& metrics=*crypto_rows->metrics;
                    report_data_metrics(metrics.statistics,metrics.decoded_bytes,metrics.decode_ms,metrics.mapping_ms);
                } else r["decoded_mib"]=double(std::uint64_t(row_width)*row_height*pixel_bytes)/1048576;
            }catch(const detail::InvalidDataValues& error){report_invalid_data(error);}
             catch(const detail::CmsFailure& error){throw Failure("colour_input_unsupported",error.what());}
             catch(...){if(crypto_rows)verify_source();throw;}
            if(impl_->observer)impl_->observer("decoded",job);
            verify_source();
            if(!crypto_rows){r["timings_ms"]["decode"]=decode_ms;r["timings_ms"]["input_colour"]=colour_ms;}
        } else if(integer_linear) {
            stage="decode";tick=Clock::now();
            const std::size_t budget=job.options.max_decode_mib*1024ULL*1024ULL;
            const std::size_t reservation=use_icc?detail::cms_reservation:0;
            // Reserve native + complete linear image + possible orientation copy
            // before allocation. Reference ICC validation fits the same reserve.
            const std::size_t per_pixel=channels.size()*(colour_plan.sample_bytes+2*sizeof(float));
            std::size_t count=std::size_t(spec.width);
            if(reservation>budget || count>(budget-reservation)/per_pixel/std::size_t(spec.height))
                throw Failure("decode_limit_exceeded","native colour source and linear buffers exceed decode budget");
            count*=std::size_t(spec.height);
            if(scanline_png) {
                auto linear=spec;linear.set_format(OIIO::TypeDesc::FLOAT);linear.erase_attribute("ICCProfile");linear.attribute("oiio:UnassociatedAlpha",0);
                working.reset(linear);order=channels;
                if(!working.localpixels())throw Failure("decode_failed","cannot allocate linear colour image");
                double colour_ms=0;
                try {
                    const bool ok=detail::png_scanline_blocks(spec.width,spec.height,spec.nchannels,
                        [&](int ybegin,int yend,void* rows) {detail::output_fault("read",std::size_t(ybegin));return in->read_scanlines(part,0,ybegin,yend,0,0,spec.nchannels,spec.format,rows);},
                        [&](const void* block,std::size_t base,std::size_t n) {
                            const auto start=Clock::now();
                            colour_plan.transform(block,static_cast<float*>(working.localpixels())+base*spec.nchannels,n,spec.nchannels);
                            colour_ms+=ms(start);
                        });
                    if(!ok)throw Failure("decode_failed",in->geterror());
                } catch(const detail::CmsFailure& e){throw Failure("colour_input_unsupported",e.what());}
                in->close();if(impl_->observer)impl_->observer("decoded",job);verify_source();
                r["timings_ms"]["decode"]=std::max(0.0,ms(tick)-colour_ms);
                r["timings_ms"]["input_colour"]=colour_ms;
            } else {
                std::vector<std::uint16_t> native16(colour_plan.sample_bytes==2?count*channels.size():0);
                std::vector<std::uint8_t> native8(colour_plan.sample_bytes==1?count*channels.size():0);
                void* native=colour_plan.sample_bytes==2?static_cast<void*>(native16.data()):static_cast<void*>(native8.data());
                if(!in->read_image(part,0,0,spec.nchannels,spec.format,native))throw Failure("decode_failed",in->geterror());
                in->close();if(impl_->observer)impl_->observer("decoded",job);verify_source();
                r["timings_ms"]["decode"]=ms(tick);tick=Clock::now();
                auto linear=spec;linear.set_format(OIIO::TypeDesc::FLOAT);linear.erase_attribute("ICCProfile");linear.attribute("oiio:UnassociatedAlpha",0);
                working.reset(linear);order=channels;
                if(!working.localpixels())throw Failure("decode_failed","cannot allocate linear colour image");
                try {colour_plan.transform(native,static_cast<float*>(working.localpixels()),count,spec.nchannels);}
                catch(const detail::CmsFailure& e){throw Failure("colour_input_unsupported",e.what());}
                r["timings_ms"]["input_colour"]=ms(tick);
            }
            r["decoded_mib"]=double(count*channels.size()*colour_plan.sample_bytes)/1048576;
        } else if(fast_srgb) {
            stage="decode";tick=Clock::now();
            const size_t count=size_t(spec.width)*size_t(spec.height)*channels.size();
            if(count>job.options.max_decode_mib*1024ULL*1024ULL)
                throw Failure("decode_limit_exceeded","decoded source buffer exceeds limit");
            auto native=spec;native.set_format(OIIO::TypeDesc::UINT8);
            native.erase_attribute("ICCProfile");native.attribute("oiio:UnassociatedAlpha",1);
            working.reset(native);
            if(!in->read_image(part,0,0,spec.nchannels,OIIO::TypeDesc::UINT8,working.localpixels()))
                throw Failure("decode_failed",in->geterror());
            in->close();if(impl_->observer)impl_->observer("decoded",job);verify_source();
            order=channels;r["decoded_mib"]=double(count)/1048576;
            r["timings_ms"]["decode"]=ms(tick);
        } else if(data) {
            stage="visualization";
            try {
                data_image=sampled?detail::read_sampled_id(*in,spec,part,*sampled,mapping,job.options.max_decode_mib*1024ULL*1024ULL):
                    crypto?detail::read_crypto_image(*in,*crypto_layout,mapping.invalid,job.options.max_decode_mib*1024ULL*1024ULL,job.options.threads):
                    detail::read_data_image(*in,spec,part,channels,mapping,job.options.max_decode_mib*1024ULL*1024ULL,job.options.threads);
                working=std::move(data_image.image);order={0,1,2,3};
                report_data_metrics(data_image.statistics,data_image.decoded_bytes,data_image.decode_ms,data_image.mapping_ms);
            }catch(const detail::InvalidDataValues& error) {
                report_invalid_data(error);
            }catch(...){in->close();verify_source();throw;}
            in->close();if(impl_->observer)impl_->observer("decoded",job);verify_source();
        } else if(deep) {
            stage="decode";tick=Clock::now();in->close();verify_source();
            detail::DeepReadOutput output;
            output.mode=transparent?detail::DeepOutputMode::associated_rgba:detail::DeepOutputMode::opaque_rgba;
            output.clamp_small_negative_alpha=job.options.deep_mode=="flatten" && chosen.candidate.kind=="colour";
            if(white_background) {
                // White is specified in the working linear basis. Transform a
                // single opaque pixel back to source before Deep composition.
                OIIO::ImageSpec bs(1,1,3,OIIO::TypeDesc::FLOAT);OIIO::ImageBuf background(bs),converted;
                check(iba::fill(background,std::vector<float>{1,1,1}),background,"colour_failed");
                if(input_space!=working_space) {
                    check(iba::colorconvert(converted,background,working_space,input_space,false,"","",config),converted,"colour_failed");
                    background=std::move(converted);
                }
                float colour[3];background.getpixel(0,0,colour);for(int c=0;c<3;++c)output.background[c]=colour[c];
            }
            detail::DeepReadLimits limits;limits.bytes=job.options.max_decode_mib*1024ULL*1024ULL;limits.samples_per_pixel=job.options.deep_samples_per_pixel;
            deep_image=detail::read_deep_image(source_path,part,deep->channels,limits,[&](const char* phase){
                if(impl_->observer)impl_->observer(std::string("deep_")+phase,job);verify_source();
            },output);
            if(deep_image.x!=spec.x || deep_image.y!=spec.y || deep_image.width!=spec.width || deep_image.height!=spec.height)
                throw Failure("source_changed","Deep geometry changed after metadata preparation",true);
            if(impl_->observer)impl_->observer("decoded",job);verify_source();
            r["decoded_mib"]=double(deep_image.bytes)/1048576;
            r["deep"]["samples"]=deep_image.samples;r["deep"]["chunks"]=deep_image.chunks;r["deep"]["peak_buffer_bytes"]=deep_image.peak_accounted_bytes;
            r["timings_ms"]["decode"]=ms(tick);
            auto flat=spec;flat.deep=false;flat.nchannels=4;flat.format=OIIO::TypeDesc::FLOAT;flat.channelformats.clear();flat.channelnames={"R","G","B","A"};flat.alpha_channel=3;flat.z_channel=-1;
            flat.attribute("oiio:UnassociatedAlpha",0);
            working=OIIO::ImageBuf(flat,deep_image.pixels.get());order={0,1,2,3};
            if(transparent)for(std::size_t p=0;p<deep_image.bytes/sizeof(float);p+=4)
                if(deep_image.pixels[p+3]==0 && (deep_image.pixels[p]!=0 || deep_image.pixels[p+1]!=0 || deep_image.pixels[p+2]!=0))
                    throw Failure("deep_transparency_unsupported","Straight PNG/WebP cannot represent zero-alpha Deep emission; choose an opaque background");
            if(deep_image.alpha_normalized_samples)
                r["warnings"].push_back("TG_DEEP_ALPHA_NORMALIZED samples="+std::to_string(deep_image.alpha_normalized_samples)+
                    " min_original_alpha="+Json(deep_image.minimum_original_alpha).dump());
        } else {
            const size_t total_limit=job.options.max_decode_mib*1024ULL*1024ULL;
            if(use_icc && total_limit<detail::cms_reservation)throw Failure("decode_limit_exceeded","ICC reservation exceeds decode budget");
            const size_t limit=(total_limit-(use_icc?detail::cms_reservation:0))/sizeof(float);
            size_t count=size_t(spec.width);
            for(size_t factor:{size_t(spec.height),input_plan.channels.size()}) {
                if(factor==0 || count>limit/factor)throw Failure("decode_limit_exceeded","decoded source buffer exceeds limit");
                count*=factor;
            }
            stage="decode";tick=Clock::now();
            TG_EXR_TICK(allocate_tick);
            TG_EXR_MARK("exr_nozero_hit",0.0);
#if defined(THUMBGEN_EXR_NOZERO) && THUMBGEN_EXR_NOZERO
            // Only a single dense FLOAT read of a flat EXR may overwrite the
            // uninitialized allocation. No pack/colour code runs unless that
            // complete read succeeds. Sparse runs and all non-EXR routes keep
            // the initialized reference allocation. Keep this owner alive
            // through every output, just like the reference pixels vector.
            if(input_format=="openexr" && !use_icc && !cmyk && spec.depth==1 &&
               !spec.get_int_attribute("openexr:luminancechroma",0) && input_plan.runs.size()==1 &&
               count>=detail::exr_nozero_min_samples) {
                exr_pixels.reset(new float[count]); // deliberately no ()
                TG_EXR_MARK("exr_nozero_hit",1.0);
            } else pixels.resize(count);
            float* colour_pixels=exr_pixels?exr_pixels.get():pixels.data();
#else
            pixels.resize(count);
            float* colour_pixels=pixels.data();
#endif
            TG_EXR_TOCK(allocate_tick,"exr_allocate_ms");
            if(cmyk && !cmyk_jpeg) {
                in->close();read_config.attribute("oiio:RawColor",1);in=OIIO::ImageInput::open(job.input,&read_config);
                if(!in || !in->seek_subimage(part,0,raw_cmyk) || raw_cmyk.nchannels!=4 || raw_cmyk.width!=spec.width || raw_cmyk.height!=spec.height ||
                   raw_cmyk.channelnames!=std::vector<std::string>{"C","M","Y","K"})
                    throw Failure("colour_input_unsupported","cannot read unmodified CMYK TIFF ink channels");
                raw_cmyk.erase_attribute("ICCProfile");
            }
            TG_EXR_TICK(read_tick);
            bool read_ok=false;
            if(cmyk_jpeg) {
                in->close();
                try{detail::read_cmyk_jpeg(job.input,spec.width,spec.height,colour_pixels);read_ok=true;}
                catch(const detail::CmsFailure& error){throw Failure("colour_input_unsupported",error.what());}
            } else if(psd) {
                try {
                    const auto native=psd->read.open();
                    const auto row_samples=spec.width*spec.nchannels;
                    std::vector<unsigned char> row(std::size_t(spec.width)*psd->read.pixel_bytes);
                    for(int y=0;y<spec.height;++y) {
                        detail::output_fault("read",std::size_t(y));
                        native->read(y,y+1,row.data());
                        if(!OIIO::convert_pixel_values(spec.format,row.data(),OIIO::TypeDesc::FLOAT,
                                colour_pixels+std::size_t(y)*row_samples,row_samples))
                            throw Failure("decode_failed","cannot convert native PSD row to float");
                    }
                    native->finish();
                    read_ok=true;
                } catch(...) {verify_source();throw;}
            } else read_ok=detail::read_selected(*in,cmyk?raw_cmyk:spec,part,input_plan,false,colour_pixels);
            TG_EXR_TOCK(read_tick,"exr_read_selected_ms");
            const std::string read_error=read_ok?std::string{}:in->geterror();
            TG_EXR_TICK(close_tick);
            if(in)in->close();
            TG_EXR_TOCK(close_tick,"exr_input_close_ms");
            if(impl_->observer)impl_->observer("decoded",job);
            verify_source();
            if(!read_ok)throw Failure("decode_failed",read_error);
            r["timings_ms"]["decode"]=ms(tick);
            r["decoded_mib"]=double(count*sizeof(float))/1048576;
            auto apply_icc=[&](float* values,int components,detail::CmsModel model,bool associated) {
                auto* profile=spec.find_attribute("ICCProfile");
                if(!profile || profile->type().basetype!=OIIO::TypeDesc::UINT8 || profile->datasize()<=0)
                    throw Failure("colour_input_unsupported","embedded ICC was discarded or is invalid");
                detail::CmsStats stats;
                try {
                    {detail::CmsInput cms(profile->data(),std::size_t(profile->datasize()),model,stats);
                     cms.apply(values,std::size_t(spec.width)*spec.height,components,associated);}
                    if(stats.live)throw detail::CmsFailure("CMS allocation ledger did not return to zero");
                } catch(const detail::CmsFailure& error){throw Failure("colour_input_unsupported",error.what());}
                r["colour"]["icc"]["peak_bytes"]=stats.peak;
            };
            if(cmyk)apply_icc(colour_pixels,4,detail::CmsModel::cmyk,false);
            TG_EXR_TICK(pack_tick);
            OIIO::ImageSpec subset=spec;
            subset.erase_attribute("ICCProfile");
            subset.nchannels=int(input_plan.channels.size());subset.format=OIIO::TypeDesc::FLOAT;subset.channelformats.clear();
            subset.channelnames.clear();for(int c:input_plan.channels)subset.channelnames.push_back(cmyk?std::vector<std::string>{"R","G","B","A"}[c]:spec.channelnames[c]);
            auto alpha=std::find(input_plan.channels.begin(),input_plan.channels.end(),spec.alpha_channel);
            subset.alpha_channel=alpha!=input_plan.channels.end()?int(alpha-input_plan.channels.begin()):-1;
            auto depth=std::find(input_plan.channels.begin(),input_plan.channels.end(),spec.z_channel);
            subset.z_channel=depth!=input_plan.channels.end()?int(depth-input_plan.channels.begin()):-1;
            OIIO::ImageBuf buffer(subset,colour_pixels);
            for(int c:channels)order.push_back(int(std::lower_bound(input_plan.channels.begin(),input_plan.channels.end(),c)-input_plan.channels.begin()));
            std::vector<std::string> names{"R","G","B"};if(order.size()==4)names.push_back("A");
            check(iba::channels(working,buffer,int(order.size()),order,{},names),working,"channels_failed");
            if(use_icc && !cmyk)apply_icc(static_cast<float*>(working.localpixels()),working.nchannels(),
                chosen.candidate.kind=="grey"?detail::CmsModel::grey:detail::CmsModel::rgb,!spec.get_int_attribute("oiio:UnassociatedAlpha",0));
            if(spec.get_int_attribute("oiio:UnassociatedAlpha",0) && order.size()==4)
                check(iba::premult(working,working),working,"alpha_failed");
            working.specmod().attribute("oiio:UnassociatedAlpha",0);
            TG_EXR_TOCK(pack_tick,"exr_pack_alpha_ms");
        }
        TG_EXR_TICK(canvas_tick);
        const size_t limit=job.options.max_decode_mib*1024ULL*1024ULL/sizeof(float);
        // resize() clamps outside the data window. Pad a cropped display window
        // with zero pixels first, rather than stretching edge pixels into it.
        if(!categorical && !streaming) {
            const auto& window=working.spec();
            if(window.x!=window.full_x || window.y!=window.full_y ||
               window.width!=window.full_width || window.height!=window.full_height) {
                size_t canvas=size_t(window.full_width);
                for(size_t factor:{size_t(window.full_height),size_t(working.nchannels())}) {
                    if(factor==0 || canvas>limit/factor)throw Failure("canvas_limit_exceeded","display canvas exceeds pixel buffer limit");
                    canvas*=factor;
                }
                auto xmax=static_cast<long long>(window.full_x)+window.full_width;
                auto ymax=static_cast<long long>(window.full_y)+window.full_height;
                if(xmax>std::numeric_limits<int>::max()||ymax>std::numeric_limits<int>::max())
                    throw Failure("invalid_dimensions","display window endpoint overflow");
                OIIO::ImageBuf padded;
                check(iba::crop(padded,working,OIIO::ROI(window.full_x,int(xmax),window.full_y,int(ymax),0,1,0,working.nchannels())),padded,"window_failed");
                working=std::move(padded);
            }
        }
        // Orient a complete, zero-origin display canvas. Some OIIO rotations
        // position cropped data incorrectly when the full window has an origin.
        if(!categorical && !streaming){working.set_origin(0,0,0);working.set_roi_full(working.roi());}
        if(!categorical && !streaming && orientation!=1) {
            OIIO::ImageBuf oriented;
            check(iba::reorient(oriented,working),oriented,"orientation_failed");working=std::move(oriented);
        }
        TG_EXR_TOCK(canvas_tick,"exr_canvas_orientation_ms");
        stage="colour";tick=Clock::now();
        TG_EXR_TICK(working_tick);
        if(!data && !opacity && !streaming && !colour_plan.linear() && input_space!=working_space)
            check(iba::colorconvert(working,working,input_space,working_space,true,"","",config),working,"colour_failed");
        TG_EXR_TOCK(working_tick,"exr_ocio_working_apply_ms");
        r["timings_ms"]["working_colour"]=ms(tick);
        const std::string filter=categorical?"nearest":job.options.preset=="fast"?"box":job.options.preset=="quality"?"lanczos3":"triangle";
        r["preset"]=job.options.preset;r["filter"]=filter;
        for(size_t output_index=0;output_index<job.outputs.size();++output_index) {
            const auto& out=job.outputs[output_index];
            Json result{{"path",out.path},{"status","failed"},{"existing_policy",out.existing}};
            std::unique_ptr<detail::TemporaryOutput> temp;
            try {
                fs::path dest=fs::u8path(out.path);
                if(out.existing!="error" && out.existing!="skip" && out.existing!="replace")throw Failure("invalid_output_policy","invalid existing output policy");
                bool exists=detail::existing_target(dest,source_path);
                if(exists && out.existing=="error")throw Failure("output_exists","output already exists");
                if(exists && out.existing=="skip") {
                    verify_source();result["status"]="skipped";result["reason"]="output_exists";
                    r["outputs"].push_back(result);continue;
                }
                verify_source();
                int display_width=(categorical || streaming)?spec.full_width:working.spec().full_width;
                int display_height=(categorical || streaming)?spec.full_height:working.spec().full_height;
                if((categorical || streaming) && transpose)std::swap(display_width,display_height);
                const auto [w,h]=detail::fit_preview(display_width,display_height,out.width,out.height);
                OIIO::ImageBuf preview;
                tick=Clock::now();
                TG_EXR_TICK(resize_tick);
                if(streaming){
                    if(c2_preview_error)std::rethrow_exception(c2_preview_error);
                    if(c2_output_errors[output_index]) {
                        try {std::rethrow_exception(c2_output_errors[output_index]);}
                        catch(const std::bad_alloc&){throw Failure("resize_failed","linear float resize failed");}
                    }
                    preview=std::move(c2_previews[output_index]);
                    if(orientation!=1){
                        preview.specmod().attribute("Orientation",orientation);
                        OIIO::ImageBuf oriented;
                        check(iba::reorient(oriented,preview),oriented,"orientation_failed");
                        preview=std::move(oriented);
                    }
                } else if(fast_srgb)
                    preview=detail::resize_srgb8(working,w,h);
                else if(integer_linear){
                    detail::output_fault_index(output_index);
                    preview=detail::resize_linear(working,w,h);
                }
                else if(crypto && w==display_width && h==display_height)
                    check(preview.copy(working),preview,"resize_failed");
                else if(categorical)
                    preview=detail::categorical_preview(data_image,w,h,job.options.max_decode_mib*1024ULL*1024ULL,job.options.threads);
                else check(iba::resize(preview,working,{{"filtername",filter}},OIIO::ROI(0,w,0,h,0,1,0,int(order.size())),job.options.threads),preview,"resize_failed");
                TG_EXR_TOCK(resize_tick,"exr_resize_sum_ms");
                result["resize_ms"]=ms(tick);tick=Clock::now();
                if(streaming)result["resize_ms"]=c2_resize_ms[output_index];
                TG_EXR_TICK(finish_tick);
                if(!transparent && preview.nchannels()==4) {
                    OIIO::ImageSpec bs(w,h,4,OIIO::TypeDesc::FLOAT);bs.alpha_channel=3;
                    OIIO::ImageBuf backdrop(bs),composite;
                    float value=white_background?1.0f:0.0f;
                    std::vector<float> colour{value,value,value,1.0f};
                    check(iba::fill(backdrop,colour),backdrop,"alpha_failed");
                    check(iba::over(composite,preview,backdrop),composite,"alpha_failed");preview=std::move(composite);
                    // A fully opaque background has alpha=1 even when a
                    // negative-lobe filter produced alpha outside [0,1].
                    // Do not let that residual alpha reweight the subsequent
                    // colour transform before RGB output discards it.
                    check(iba::fill(preview,colour,OIIO::ROI(0,w,0,h,0,1,3,4),job.options.threads),preview,"alpha_failed");
                }
                TG_EXR_TICK(output_colour_tick);
                if(!data && !opacity) {
                    if(display.empty())
                        check(iba::colorconvert(preview,preview,working_space,output_space,true,"","",config),preview,"colour_failed");
                    else
                        check(iba::ociodisplay(preview,preview,display,view,working_space,"",true,false,"","",config),preview,"colour_failed");
                }
                TG_EXR_TOCK(output_colour_tick,"exr_ocio_output_apply_sum_ms");
                if(transparent && preview.nchannels()==4) {
                    if(deep) {
                        const auto* p=static_cast<const float*>(preview.localpixels());
                        if(!p || !preview.contiguous())throw Failure("deep_transparency_unsupported","Deep transparent preview must be contiguous RGBA");
                        for(std::size_t i=0;i<std::size_t(w)*h*4;i+=4)
                            if(p[i+3]==0 && (p[i]!=0 || p[i+1]!=0 || p[i+2]!=0))
                                throw Failure("deep_transparency_unsupported","Straight PNG/WebP cannot represent zero-alpha Deep emission after filtering/colour conversion");
                    }
                    // Supply straight display RGB explicitly. PNG and WebP plugins
                    // otherwise deassociate in different spaces (WebP uses gamma 2.2).
                    check(iba::unpremult(preview,preview),preview,"alpha_failed");
                    preview.specmod().attribute("oiio:UnassociatedAlpha",1);
                }
                if(!transparent || out.format=="jpeg") {
                    OIIO::ImageBuf rgb;std::vector<int> rgb_order{0,1,2};
                    check(iba::channels(rgb,preview,3,rgb_order),rgb,"channels_failed");preview=std::move(rgb);
                }
                // Processing preserves source metadata. A source compression
                // (EXR zip, TIFF lzw, WebP lossless, or codec:quality) must not
                // override the requested output codec and quality.
                preview.specmod().erase_attribute("compression");
                if(out.format=="png") {
                    preview.specmod().attribute("png:compressionLevel",job.options.preset=="fast"?1:job.options.preset=="quality"?6:3);
                    preview.specmod().attribute("png:filter",248); // PNG_ALL_FILTERS, explicit adaptive filtering.
                }
                if(out.format=="jpeg" || out.format=="webp")
                    preview.specmod().attribute("compression",out.format+":"+std::to_string(out.quality));
                preview.specmod().attribute("CompressionQuality",out.quality);
                preview.specmod().attribute("oiio:ColorSpace",opacity || display.empty()?"sRGB":"display-referred");
                TG_EXR_TICK(reserve_tick);
                fs::path temporary;
                if(impl_->control.reserve) {
                    temporary=fs::u8path(impl_->control.reserve(job,output_index));
                    if(temporary.empty() || !temporary.is_absolute())throw Failure("temporary_create_failed","controller must reserve an absolute temporary path");
                    auto a=fs::weakly_canonical(temporary),b=fs::weakly_canonical(dest);
#ifdef _WIN32
                    bool same=CompareStringOrdinal(a.c_str(),int(a.native().size()),b.c_str(),int(b.native().size()),TRUE)==CSTR_EQUAL;
#else
                    bool same=a==b;
#endif
                    if(same)throw Failure("temporary_create_failed","controller temporary path aliases the final output");
                    if(detail::existing_target(temporary,source_path))throw Failure("output_exists","reserved temporary path already exists");
                } else {
                    temp=std::make_unique<detail::TemporaryOutput>(dest,out.format);temporary=temp->path();
                }
                TG_EXR_TOCK(reserve_tick,"exr_output_reserve_sum_ms");
                detail::output_fault("encode",output_index);
                write_preview(preview,temporary,job.options.threads,
                    !data && transparent && preview.nchannels()==4 TG_EXR_PROFILE_ARG);
                if(impl_->observer)impl_->observer("encoded",job);
                verify_source();
                TG_EXR_TICK(commit_tick);
                detail::output_fault("commit",output_index);
                bool committed;
                if(impl_->control.commit) {
                    auto encoded=result;encoded["status"]="success";encoded["width"]=w;encoded["height"]=h;
                    encoded["format"]=out.format;encoded["finish_ms"]=ms(tick);
                    committed=impl_->control.commit(job,output_index,temporary.u8string(),{{"base",r},{"output",encoded}});
                    if(!committed && out.existing!="skip")throw Failure("commit_failed","controller returned skip for a non-skip policy");
                } else committed=temp->commit(dest,source_path,out.existing);
                TG_EXR_TOCK(commit_tick,"exr_output_commit_sum_ms");
                TG_EXR_TOCK(finish_tick,"exr_finish_sum_ms");
                if(committed) {
                    result["status"]="success";result["width"]=w;result["height"]=h;
                    result["finish_ms"]=ms(tick);result["format"]=out.format;
                } else {result["status"]="skipped";result["reason"]="output_exists";}
            }catch(const Failure& e){
                if(e.code=="source_changed")r["source_check"]["stable"]=false;
                result["error"]={{"code",e.code},{"message",e.what()},{"retryable",e.retryable}};
            }
             catch(const fs::filesystem_error& e){result["error"]={{"code","output_failed"},{"message",detail::error_message(e.code())}};}
             catch(const std::exception& e){result["error"]={{"code","output_failed"},{"message",e.what()}};}
            if(temp) {
                auto error=temp->cleanup();
                if(!error.empty())r["warnings"].push_back("temporary cleanup failed: "+temp->path().u8string()+": "+error);
            }
            r["outputs"].push_back(result);
        }
        size_t successes=0,skips=0;for(const auto& output:r["outputs"]) {
            if(output["status"]=="success")++successes;
            if(output["status"]=="skipped")++skips;
        }
        r["ok"]=successes+skips==job.outputs.size();
        r["status"]=skips==job.outputs.size()?"skipped":r["ok"].get<bool>()?"success":successes+skips?"partial":"failed";
    }catch(const detail::DeepFailure& e){
        warn_unresolved(e.code);
        r["error"]={{"code",e.code},{"message",e.what()},{"stage",stage},{"retryable",false}};
    }catch(const Failure& e){
        if(e.code=="source_changed" && r.contains("source_check"))r["source_check"]["stable"]=false;
        r["error"]={{"code",e.code},{"message",e.what()},{"stage",stage},{"retryable",e.retryable}};
    }
     catch(const std::exception& e){r["error"]={{"code","conversion_failed"},{"message",e.what()},{"stage",stage}};}
    r["timings_ms"]["total"]=ms(started);
    return r;
}
}
